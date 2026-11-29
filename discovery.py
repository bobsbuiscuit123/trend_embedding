"""Run keyword-free discovery from one local worker process."""
import argparse
import logging
import signal
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import storage
from discovery_store import (
    BudgetExhausted, CollectorBusy, add_snapshot, collector_lock, expire_observations,
    next_reset, queue_manual, recover_worker, run_parameters, settings, stamp,
)
from youtube_api import DETAILS_BATCH_SIZE, YouTube, YouTubeError, api_session
from postgres import dashboard_url, is_postgres

LOG = logging.getLogger("trendradar")
SEARCH_FIELDS = "nextPageToken,pageInfo,items(id(videoId),snippet(publishedAt,channelId))"


@dataclass(frozen=True)
class Method:
    name: str
    interval_minutes: int
    newest_days: int
    oldest_days: int
    order: str


METHODS = {
    "A": Method("Fresh uploads", 30, 0, 1, "date"),
    "B": Method("Developing popularity", 120, 1, 7, "viewCount"),
    "C": Method("Sustained popularity", 240, 7, 21, "viewCount"),
}


def search_parameters(method, execution):
    search = METHODS[method]
    end = execution.astimezone(UTC).replace(microsecond=0)
    return {
        "part": "snippet",
        "type": "video",
        "videoDuration": "short",
        "maxResults": 50,
        "order": search.order,
        "publishedAfter": (end - timedelta(days=search.oldest_days)).isoformat(timespec="seconds"),
        "publishedBefore": (end - timedelta(days=search.newest_days)).isoformat(timespec="seconds"),
        "fields": SEARCH_FIELDS,
    }


def current_slot(moment, method):
    interval = METHODS[method].interval_minutes * 60
    return datetime.fromtimestamp(int(moment.timestamp()) // interval * interval, UTC)


def next_slots(db, now):
    slots = {}
    for method in METHODS:
        slot = current_slot(now, method)
        if db.execute("SELECT 1 FROM search_runs WHERE method=? AND scheduled_at=?", (method, stamp(slot))).fetchone():
            slot += timedelta(minutes=METHODS[method].interval_minutes)
        slots[method] = slot
    return slots


def pending_slots_today(db, now):
    # Count future UTC slots until the next Pacific reset. This also works
    # on the two days each year with 23 or 25 hours in the quota day.
    last_second = next_reset(now) - timedelta(seconds=1)
    future = sum(max(0, ((last_second - slot) // timedelta(minutes=METHODS[method].interval_minutes)) + 1)
                 for method, slot in next_slots(db, now).items())
    queued = db.execute("SELECT count(*) FROM search_runs WHERE status='queued' AND scheduled_at IS NOT NULL").fetchone()[0]
    return future + queued


def enqueue_due(db, now):
    """On restart claim just the current slot for each method."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        for method, slot in next_slots(db, now).items():
            if slot > now:
                continue
            prior = db.execute("""
                SELECT id FROM search_runs WHERE method=? AND status='queued'
            """, (method,)).fetchone()
            if prior:
                db.execute("UPDATE search_runs SET scheduled_at=? WHERE id=?", (stamp(slot), prior["id"]))
            else:
                db.execute("""
                    INSERT INTO search_runs(method, scheduled_at, queued_at, status)
                    VALUES (?, ?, ?, 'queued') ON CONFLICT DO NOTHING
                """, (method, stamp(slot), stamp(now)))


def save_page(db, run_id, page, request_id, payload, observed_at):
    """Persist each returned position before making a metadata request."""
    items = payload["items"]
    observed = stamp(observed_at)
    new_videos = new_in_run = 0
    with db:
        db.execute("""
            INSERT INTO search_pages
                (run_id, page_number, request_id, observed_at, results_returned, new_videos, new_ids_in_run,
                 has_next_page, reported_total)
            VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)
        """, (run_id, page, request_id, observed, len(items), int(bool(payload.get("nextPageToken"))),
              (payload.get("pageInfo") or {}).get("totalResults")))
        offset = db.execute("""
            SELECT coalesce(sum(results_returned), 0) FROM search_pages WHERE run_id=? AND page_number<?
        """, (run_id, page)).fetchone()[0]
        method = db.execute("SELECT method FROM search_runs WHERE id=?", (run_id,)).fetchone()[0]
        for position, item in enumerate(items, start=1):
            video_id = (item.get("id") or {}).get("videoId")
            if not video_id:
                continue
            snippet = item.get("snippet") or {}
            published, age = None, None
            if snippet.get("publishedAt"):
                try:
                    parsed = datetime.fromisoformat(snippet["publishedAt"])
                    if parsed.tzinfo is not None:
                        published = stamp(parsed)
                        age = int((observed_at - parsed).total_seconds())
                except (ValueError, TypeError):
                    pass
            channel_id = snippet.get("channelId") or None
            distinct_in_run = not db.execute("""
                SELECT 1 FROM search_appearances WHERE run_id=? AND video_id=? LIMIT 1
            """, (run_id, video_id)).fetchone()
            # A placeholder keeps the history available if videos.list fails
            # or if YouTube omits the video from its metadata response.
            created = db.execute("""
                INSERT INTO videos(video_id, video_url, channel_id, published_at, collected_at,
                    metadata_updated_at, shorts_status, transcript_status, first_discovered_at,
                    last_seen_at, first_search_method, availability)
                VALUES (?, ?, ?, ?, ?, ?, 'unknown', 'not_requested', ?, ?, ?, 'pending')
                ON CONFLICT(video_id) DO NOTHING
            """, (video_id, f"https://www.youtube.com/watch?v={video_id}", channel_id, published,
                  observed, None if is_postgres(db) else "", observed, observed, method)).rowcount
            if not created:
                db.execute("UPDATE videos SET last_seen_at=? WHERE video_id=? AND (last_seen_at IS NULL OR last_seen_at<?)",
                           (observed, video_id, observed))
            db.execute("""
                INSERT INTO search_appearances(run_id, page_number, rank, video_id, observed_at,
                    age_seconds, channel_id, is_new) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (run_id, page, offset + position, video_id, observed, age, channel_id, created))
            new_videos += created
            new_in_run += distinct_in_run
        db.execute("""
            UPDATE search_pages SET new_videos=?, new_ids_in_run=? WHERE run_id=? AND page_number=?
        """, (new_videos, new_in_run, run_id, page))
    return new_videos, new_in_run


def enrich_run(db, api, run_id):
    # Fetch each ID once per run. Rediscovery in a later run gets a new
    # measurement. The join exposes when each measurement actually happened.
    new_by_video = {
        row["video_id"]: bool(row["new"]) for row in db.execute("""
            SELECT video_id, max(is_new) AS new FROM search_appearances
            WHERE run_id=? GROUP BY video_id ORDER BY min(rank)
        """, (run_id,))
    }
    ids = list(new_by_video)
    missing = 0
    for start in range(0, len(ids), DETAILS_BATCH_SIZE):
        batch = ids[start:start + DETAILS_BATCH_SIZE]
        records, request_id, _ = api.videos(batch, run_id=run_id)
        with db:
            for record in records:
                db.execute(storage.UPSERT_VIDEO, record)
                source = "initial_discovery" if new_by_video[record["video_id"]] else "rediscovery"
                add_snapshot(db, request_id, record, source)
        missing += len(batch) - len(records)
    return missing


def run_search(db, api, run, *, scheduled_worker=True, first_page_only=False):
    run_id, method = run["id"], run["method"]
    start = api.now()
    params = search_parameters(method, start)
    encoded = run_parameters(params)
    cfg = settings(db)
    with db:
        db.execute("""
            UPDATE search_runs SET status='running', started_at=?, window_after=?, window_before=?,
                sort_order=?, parameters=? WHERE id=?
        """, (stamp(start), params["publishedAfter"], params["publishedBefore"], params["order"], encoded, run_id))

    status, error = "success", None
    completed = 0
    token = None
    seen_tokens = set()
    limit = 1 if first_page_only else cfg["max_pages"]

    def protected(page):
        if page == 1 and run["scheduled_at"]:
            return 0
        scheduled = pending_slots_today(db, api.now()) if scheduled_worker else 0
        return scheduled + (settings(db)["reserve"] if page > 1 else 0)

    try:
        identical = db.execute("""
            SELECT 1 FROM search_runs r JOIN search_pages p ON p.run_id=r.id
            WHERE r.id!=? AND r.method=? AND r.parameters=? LIMIT 1
        """, (run_id, method, encoded)).fetchone()
        if identical:
            raise BudgetExhausted("An identical search window already returned results.")
        for page in range(1, limit + 1):
            request = {**params, "pageToken": token} if token else params
            try:
                payload, request_id, observed = api.get("search", request, run_id=run_id,
                                                        protected=lambda: protected(page))
            except BudgetExhausted as exc:
                if not completed:
                    raise
                # The first page still counts as a complete bounded search.
                if db.execute("SELECT 1 FROM api_requests WHERE run_id=? AND error IS NOT NULL", (run_id,)).fetchone():
                    status, error = "partial", str(exc)
                break
            except YouTubeError as exc:
                status, error = ("partial" if completed else "failed"), str(exc)
                break
            new, distinct = save_page(db, run_id, page, request_id, payload, observed)
            completed += 1
            token = payload.get("nextPageToken")
            # Token presence alone did not predict additional yield in the
            # probe. Continue only when the previous page found enough new IDs.
            if (not token or token in seen_tokens or new < cfg["min_new_ids"]
                    or new * 5 < distinct or len(payload["items"]) < 50):
                break
            seen_tokens.add(token)

        if completed:
            missing = enrich_run(db, api, run_id)
            if missing:
                note = f"YouTube did not return metadata for {missing} video(s). Their search appearances are saved."
                error = f"{error} {note}" if error else note
                status = "partial"
    except BudgetExhausted as exc:
        status, error = ("partial" if completed else "skipped"), str(exc)
    except YouTubeError as exc:
        status, error = ("partial" if completed else "failed"), str(exc)
    except KeyboardInterrupt:
        status, error = "interrupted", "Collector stopped before this run finished."
        raise
    except Exception:
        status, error = ("partial" if completed else "failed"), "A local storage or response processing error occurred."
        raise
    finally:
        ended = api.now()
        with db:
            db.execute("""
                UPDATE search_runs SET finished_at=?, duration_seconds=?, status=?, error=?,
                    unique_channels=(SELECT count(DISTINCT channel_id) FROM search_appearances WHERE run_id=search_runs.id)
                WHERE id=?
            """, (stamp(ended), max(0, (ended - start).total_seconds()), status, error, run_id))
        if error:
            LOG.warning("Search %s #%s %s. %s", method, run_id, status, error)
        else:
            LOG.info("Search %s #%s %s, %s page(s).", method, run_id, status, completed)
    return status


def collect_next(db, api):
    now = api.now()
    cfg = settings(db)
    if cfg["paused"] or (cfg["blocked_until"] and cfg["blocked_until"] > stamp(now)):
        return False
    enqueue_due(db, now)
    # Prefer regular searches over optional manual work when both are ready.
    run = db.execute("""
        SELECT * FROM search_runs WHERE status='queued'
        ORDER BY scheduled_at IS NULL, scheduled_at, id LIMIT 1
    """).fetchone()
    if run is None:
        return False
    run_search(db, api, run)
    return True


def heartbeat(db, mode, now):
    with db:
        db.execute("UPDATE collector_settings SET worker_mode=?, heartbeat_at=? WHERE id=1",
                   (mode, stamp(now)))


def refresh_aging_cache(db, api):
    cutoff = stamp(api.now() - timedelta(days=27))
    ids = [row["video_id"] for row in db.execute("""
        SELECT video_id FROM videos WHERE availability='available' AND metadata_updated_at BETWEEN '1' AND ?
        ORDER BY metadata_updated_at LIMIT ?
    """, (cutoff, DETAILS_BATCH_SIZE))]
    if ids:
        requested_at = stamp(api.now())
        records, request_id, _ = api.videos(ids)
        storage.save_refreshed_batch(db, ids, records, requested_at, request_id)


def serve(db, api):
    next_housekeeping = api.now()
    while True:
        now = api.now()
        heartbeat(db, "scheduler", now)
        if collect_next(db, api):
            continue
        if now >= next_housekeeping:
            expire_observations(db, now)
            next_housekeeping = now + timedelta(minutes=5)
            if not settings(db)["paused"]:
                try:
                    refresh_aging_cache(db, api)
                except (BudgetExhausted, YouTubeError) as exc:
                    LOG.warning("Metadata maintenance deferred. %s", exc)
        time.sleep(5)


def standalone(db, api, method, first_page_only):
    if settings(db)["paused"]:
        raise BudgetExhausted("Collection is paused. Resume it on the Collection controls page.")
    queue_manual(db, method, api.now())
    run = db.execute("SELECT * FROM search_runs WHERE method=? AND status='queued'", (method,)).fetchone()
    return run_search(db, api, run, scheduled_worker=False, first_page_only=first_page_only)


def main():
    parser = argparse.ArgumentParser(description="Run TrendRadar keyword-free discovery.")
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("schedule", help="Run the A/B/C collector in this terminal.")
    manual = subcommands.add_parser("run", help="Run one search when the scheduler is stopped.")
    manual.add_argument("method", choices=METHODS)
    manual.add_argument("--first-page-only", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)sZ %(levelname)s %(message)s")
    logging.Formatter.converter = time.gmtime

    def stop(_signal, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        if dashboard_url(storage.ROOT):
            raise CollectorBusy("This dashboard uses PostgreSQL. Run production searches through GitHub Actions.")
        with collector_lock(storage.DATABASE_PATH), storage.open_database(storage.DATABASE_PATH) as db, api_session(storage.ROOT) as session:
            api = YouTube(db, session)
            recover_worker(db, api.now())
            expire_observations(db, api.now())
            heartbeat(db, "scheduler" if args.command == "schedule" else "manual", api.now())
            try:
                if args.command == "schedule":
                    LOG.info("Collector is running on UTC slots. Press Ctrl+C to stop.")
                    serve(db, api)
                else:
                    outcome = standalone(db, api, args.method, args.first_page_only)
                    return 0 if outcome in ("success", "partial") else 1
            finally:
                heartbeat(db, None, api.now())
    except KeyboardInterrupt:
        LOG.info("Collector stopped. Completed observations are saved.")
        return 0
    except (CollectorBusy, BudgetExhausted, YouTubeError, sqlite3.Error, OSError) as exc:
        LOG.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
