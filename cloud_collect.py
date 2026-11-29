"""One bounded GitHub Actions collection job, backed by PostgreSQL."""
import argparse
import logging
import os
import signal
import time
from datetime import UTC, datetime

import discovery
import storage
from discovery_store import recover_worker, settings, stamp
from postgres import DatabaseUnavailable, cloud_lock, open_postgres
from youtube_api import YouTube, YouTubeError, api_session

LOG = logging.getLogger("trendradar")
STORAGE_HOLD_BYTES = 400 * 1024 * 1024
TRACKED_TABLES = ("videos", "discoveries", "search_runs", "search_appearances", "engagement_snapshots")


def record_start(db, run_key, attempt, mode, now):
    with db:
        db.execute("""
            UPDATE cloud_jobs SET status='interrupted', finished_at=?, error='Previous worker stopped before finishing.'
            WHERE status='running'
        """, (stamp(now),))
        slot = discovery.current_slot(now, "A") if mode == "due" else None
        return db.execute("""
            INSERT INTO cloud_jobs(run_key,attempt,mode,scheduled_at,started_at,status)
            VALUES (?, ?, ?, ?, ?, 'running') ON CONFLICT DO NOTHING RETURNING attempt
        """, (run_key, attempt, mode, stamp(slot) if slot else None, stamp(now))).fetchone() is not None


def one_page(db, api, method):
    # This is an explicit workflow dispatch. Allow one page while paused so
    # deployment can be checked before recurring collection is turned on.
    run = db.execute("SELECT * FROM search_runs WHERE method=? AND status='queued'", (method,)).fetchone()
    if run is None:
        run = db.execute("""
            INSERT INTO search_runs(method,queued_at,status) VALUES (?, ?, 'queued') RETURNING *
        """, (method, stamp(api.now()))).fetchone()
    status = discovery.run_search(db, api, run, scheduled_worker=False, first_page_only=True)
    if status == "success" and not db.execute("""
        SELECT 1 FROM search_appearances a JOIN api_requests q ON q.run_id=a.run_id
        JOIN engagement_snapshots s ON s.request_id=q.id AND s.video_id=a.video_id
        WHERE a.run_id=? LIMIT 1
    """, (run["id"],)).fetchone():
        raise DatabaseUnavailable("The smoke search produced no video with a persisted measurement. Try a new dispatch later.")
    return status


def run_job(db, api, mode, method, run_key, attempt, clock=None, *, require_cron=True):
    clock = clock or (lambda: datetime.now(UTC))
    with cloud_lock(db) as acquired:
        if not acquired:
            LOG.info("Another worker owns the PostgreSQL collection lock.")
            return True
        now = clock()
        if not record_start(db, run_key, attempt, mode, now):
            return True
        state, error, size = "failed", None, None
        try:
            recover_worker(db, now)
            if db.execute("SELECT version FROM schema_migrations").fetchone()[0] != 1:
                raise DatabaseUnavailable("Supabase is missing the expected TrendRadar migration.")
            if require_cron and not db.execute("SELECT trendradar.retention_scheduled()").fetchone()[0]:
                raise DatabaseUnavailable("Install and activate the Supabase retention schedule before using the workflow.")
            if not db.execute("SELECT trendradar.apply_retention()").fetchone()[0]:
                raise DatabaseUnavailable("Retention did not acquire its database lock.")
            size = db.execute("SELECT pg_database_size(current_database())").fetchone()[0]
            if mode == "check":
                for table in TRACKED_TABLES:
                    LOG.info("%s rows = %s", table, db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
                state = "success"
            elif size >= STORAGE_HOLD_BYTES:
                state = "storage_hold"
                error = "Collection paused at the 400 MiB database safeguard. Check Supabase usage."
            elif mode == "smoke":
                # GitHub retries reuse the run ID. An earlier attempt may
                # already have spent a search, even if it was interrupted.
                previous = db.execute("""
                    SELECT status FROM cloud_jobs WHERE run_key=? AND attempt<>? ORDER BY attempt LIMIT 1
                """, (run_key, attempt)).fetchone()
                state = previous["status"] if previous else one_page(db, api, method)
                if state not in {"success", "partial"}:
                    state = "failed"
                if state != "success":
                    error = "Inspect the recorded search for the smoke test result."
            elif settings(db)["paused"]:
                state = "paused"
            elif not db.execute("SELECT 1 FROM cloud_jobs WHERE mode='smoke' AND status='success' LIMIT 1").fetchone():
                raise DatabaseUnavailable("Run a successful one-page smoke test before enabling recurring collection.")
            else:
                before = db.execute("SELECT coalesce(max(id),0) FROM api_requests").fetchone()[0]
                # At most three scheduled and three manually queued methods
                # can be processed. Persisted slots and locks enforce idempotency.
                for _ in range(6):
                    if not discovery.collect_next(db, api):
                        break
                failures = db.execute("""
                    SELECT count(DISTINCT r.id) FROM search_runs r JOIN api_requests q ON q.run_id=r.id
                    WHERE q.id>? AND r.status IN ('partial','failed','interrupted')
                """, (before,)).fetchone()[0]
                state = "partial" if failures else "success"
                if failures:
                    error = f"{failures} search execution(s) had an error."
        except KeyboardInterrupt:
            state, error = "interrupted", "Cloud collection stopped before completion."
            raise
        except (DatabaseUnavailable, YouTubeError) as exc:
            error = str(exc)
        except Exception:
            error = "Cloud collection encountered a local processing or database error."
        finally:
            db.execute("""
                UPDATE cloud_jobs SET finished_at=?, status=?, error=?, database_bytes=?
                WHERE run_key=? AND attempt=?
            """, (stamp(clock()), state, error, size, run_key, attempt))
            LOG.info("Cloud job %s %s; database bytes: %s.", mode, state, size)
            if error:
                LOG.warning("%s", error)
        return state in {"success", "paused"}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("check", "smoke", "due"))
    parser.add_argument("--method", choices=tuple(discovery.METHODS), default="A")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)sZ %(levelname)s %(message)s")
    logging.Formatter.converter = time.gmtime

    def interrupt(_signal, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    try:
        if os.environ.get("GITHUB_ACTIONS") != "true":
            raise DatabaseUnavailable("Use the GitHub Actions workflow for production collection.")
        with open_postgres(os.getenv("TREND_COLLECTOR_DATABASE_URL")) as db:
            run_key = os.environ["GITHUB_RUN_ID"]
            attempt = int(os.environ.get("GITHUB_RUN_ATTEMPT", "1"))
            if args.mode == "check":
                return 0 if run_job(db, None, args.mode, args.method, run_key, attempt) else 1
            with api_session(storage.ROOT) as session:
                return 0 if run_job(db, YouTube(db, session), args.mode, args.method, run_key, attempt) else 1
    except (DatabaseUnavailable, YouTubeError) as exc:
        LOG.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
