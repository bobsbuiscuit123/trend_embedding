"""SQLite records and coordination for the local discovery worker."""
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import fcntl

from postgres import is_postgres

PACIFIC = ZoneInfo("America/Los_Angeles")
RETENTION_DAYS = 30

SCHEMA = """
CREATE TABLE search_runs (
    id INTEGER PRIMARY KEY,
    method TEXT NOT NULL CHECK (method IN ('A', 'B', 'C')),
    scheduled_at TEXT,
    queued_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    window_after TEXT,
    window_before TEXT,
    sort_order TEXT,
    parameters TEXT,
    status TEXT NOT NULL CHECK (status IN ('queued','running','success','partial','failed','skipped','interrupted')),
    error TEXT,
    duration_seconds REAL,
    UNIQUE (method, scheduled_at)
);
CREATE UNIQUE INDEX one_active_method ON search_runs(method) WHERE status IN ('queued', 'running');
CREATE INDEX recent_runs ON search_runs(started_at DESC);
CREATE TABLE api_requests (
    id INTEGER PRIMARY KEY,
    run_id INTEGER REFERENCES search_runs(id),
    resource TEXT NOT NULL CHECK (resource IN ('search', 'videos')),
    quota_day TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    finished_at TEXT,
    parameters TEXT,
    http_status INTEGER,
    error TEXT
);
CREATE INDEX requests_by_quota_day ON api_requests(quota_day, resource);
CREATE INDEX requests_by_run ON api_requests(run_id, resource);
CREATE TABLE search_pages (
    run_id INTEGER NOT NULL REFERENCES search_runs(id),
    page_number INTEGER NOT NULL CHECK (page_number > 0),
    request_id INTEGER NOT NULL UNIQUE REFERENCES api_requests(id),
    observed_at TEXT NOT NULL,
    results_returned INTEGER NOT NULL,
    new_videos INTEGER NOT NULL,
    new_ids_in_run INTEGER NOT NULL,
    has_next_page INTEGER NOT NULL CHECK (has_next_page IN (0, 1)),
    reported_total INTEGER,
    PRIMARY KEY (run_id, page_number)
);
CREATE TABLE search_appearances (
    run_id INTEGER NOT NULL,
    page_number INTEGER NOT NULL,
    rank INTEGER NOT NULL CHECK (rank > 0),
    video_id TEXT NOT NULL REFERENCES videos(video_id),
    observed_at TEXT NOT NULL,
    age_seconds INTEGER,
    channel_id TEXT,
    is_new INTEGER NOT NULL CHECK (is_new IN (0, 1)),
    FOREIGN KEY (run_id, page_number) REFERENCES search_pages(run_id, page_number),
    PRIMARY KEY (run_id, rank)
);
CREATE INDEX appearances_by_video ON search_appearances(video_id, observed_at);
CREATE INDEX appearances_by_date ON search_appearances(observed_at);
CREATE INDEX appearances_by_run_video ON search_appearances(run_id, video_id);
CREATE TABLE engagement_snapshots (
    request_id INTEGER NOT NULL REFERENCES api_requests(id),
    video_id TEXT NOT NULL REFERENCES videos(video_id),
    observed_at TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('initial_discovery','rediscovery','metadata_refresh')),
    view_count INTEGER,
    like_count INTEGER,
    comment_count INTEGER,
    expired_at TEXT,
    PRIMARY KEY (request_id, video_id)
);
CREATE INDEX snapshots_by_video ON engagement_snapshots(video_id, observed_at);
CREATE INDEX snapshots_by_date ON engagement_snapshots(observed_at) WHERE expired_at IS NULL;
CREATE TABLE collector_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    daily_budget INTEGER NOT NULL DEFAULT 100 CHECK (daily_budget > 0),
    reserve INTEGER NOT NULL DEFAULT 10 CHECK (reserve >= 0 AND reserve < daily_budget),
    max_pages INTEGER NOT NULL DEFAULT 2 CHECK (max_pages BETWEEN 1 AND 10),
    min_new_ids INTEGER NOT NULL DEFAULT 5 CHECK (min_new_ids BETWEEN 1 AND 50),
    paused INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)),
    worker_mode TEXT,
    heartbeat_at TEXT,
    blocked_until TEXT,
    block_reason TEXT,
    last_retention_at TEXT
);
INSERT INTO collector_settings(id) VALUES (1);
CREATE INDEX videos_by_first_discovery ON videos(first_discovered_at);
CREATE INDEX videos_by_publication ON videos(published_at);
CREATE INDEX videos_by_metadata_age ON videos(metadata_updated_at);
"""

# Each run appears once here. Count a repeated ID once in its new/known totals,
# and count every occurrence independently.
RUN_SUMMARY = """
SELECT r.*,
    (SELECT count(*) FROM api_requests q WHERE q.run_id=r.id AND q.resource='search') AS search_calls,
    (SELECT count(*) FROM api_requests q WHERE q.run_id=r.id AND q.resource='videos') AS metadata_calls,
    (SELECT count(*) FROM search_pages p WHERE p.run_id=r.id) AS pages,
    coalesce((SELECT sum(p.results_returned) FROM search_pages p WHERE p.run_id=r.id), 0) AS results,
    (SELECT count(*) FROM search_appearances a WHERE a.run_id=r.id AND a.is_new=1) AS new_videos,
    (SELECT count(DISTINCT a.video_id) FROM search_appearances a WHERE a.run_id=r.id) -
        (SELECT count(*) FROM search_appearances a WHERE a.run_id=r.id AND a.is_new=1) AS rediscovered,
    coalesce(r.unique_channels, (SELECT count(DISTINCT a.channel_id) FROM search_appearances a WHERE a.run_id=r.id)) AS channels
FROM search_runs r
"""


def run_summary(db):
    if not is_postgres(db):
        return RUN_SUMMARY
    # Older cloud runs retain aggregate counts after source rows expire.
    return RUN_SUMMARY.replace(
        "coalesce((SELECT sum(p.results_returned)", "coalesce(r.archived_results, (SELECT sum(p.results_returned)"
    ).replace(
        "(SELECT count(*) FROM search_appearances a WHERE a.run_id=r.id AND a.is_new=1) AS new_videos",
        "coalesce(r.archived_new,(SELECT count(*) FROM search_appearances a WHERE a.run_id=r.id AND a.is_new=1)) AS new_videos",
    ).replace(
        "(SELECT count(DISTINCT a.video_id) FROM search_appearances a WHERE a.run_id=r.id) -",
        "coalesce(r.archived_rediscovered,(SELECT count(DISTINCT a.video_id) FROM search_appearances a WHERE a.run_id=r.id) -",
    ).replace("a.is_new=1) AS rediscovered", "a.is_new=1)) AS rediscovered")

# Metrics are attached to the same run that requested them. Observation time
# for the search and measurement time for the metrics are separate columns.
APPEARANCES = """
SELECT a.*, r.method, r.window_after, r.window_before,
       s.observed_at AS measured_at, s.view_count, s.like_count, s.comment_count, s.expired_at
FROM search_appearances a
JOIN search_runs r ON r.id=a.run_id
LEFT JOIN engagement_snapshots s ON s.video_id=a.video_id AND s.request_id=(
    SELECT q.id FROM api_requests q
    JOIN engagement_snapshots x ON x.request_id=q.id AND x.video_id=a.video_id
    WHERE q.run_id=a.run_id AND q.resource='videos' ORDER BY q.id LIMIT 1
)
"""


def stamp(moment=None):
    """Write timezone-aware UTC timestamps in a sortable format."""
    return (moment or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="microseconds")


def quota_day(moment):
    return moment.astimezone(PACIFIC).date().isoformat()


def next_reset(moment):
    next_day = moment.astimezone(PACIFIC).date() + timedelta(days=1)
    return datetime.combine(next_day, datetime.min.time(), PACIFIC).astimezone(UTC)


def migrate(db, base_schema):
    if db.execute("PRAGMA user_version").fetchone()[0] >= 2:
        return
    # Another process may migrate while this connection waits for the lock.
    with db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version >= 2:
            return
        if version == 0:
            for sql in base_schema.split(";"):
                if sql.strip():
                    db.execute(sql)
            db.execute("ALTER TABLE videos ADD COLUMN first_discovered_at TEXT")
            db.execute("ALTER TABLE videos ADD COLUMN last_seen_at TEXT")
            db.execute("ALTER TABLE videos ADD COLUMN first_search_method TEXT")
            db.execute("ALTER TABLE videos ADD COLUMN availability TEXT NOT NULL DEFAULT 'available'")
            db.execute("""
                UPDATE videos SET first_discovered_at=collected_at,
                    last_seen_at=max(collected_at, coalesce(
                        (SELECT max(d.discovered_at) FROM discoveries d WHERE d.video_id=videos.video_id), collected_at))
            """)
            for sql in SCHEMA.split(";"):
                if sql.strip():
                    db.execute(sql)
        db.execute("ALTER TABLE search_runs ADD COLUMN unique_channels INTEGER")
        db.execute("""
            UPDATE search_runs SET unique_channels=(
                SELECT count(DISTINCT channel_id) FROM search_appearances WHERE run_id=search_runs.id
            ) WHERE finished_at IS NOT NULL
        """)
        db.execute("PRAGMA user_version=2")


def settings(db):
    return db.execute("SELECT * FROM collector_settings WHERE id=1").fetchone()


def requests_used(db, now):
    return db.execute(
        "SELECT count(*) FROM api_requests WHERE resource='search' AND quota_day=?",
        (quota_day(now),),
    ).fetchone()[0]


class BudgetExhausted(Exception):
    """The local daily cap or reserved allowance would be crossed."""


class CollectorBusy(Exception):
    """A worker or terminal collection command already owns the lock."""


@contextmanager
def collector_lock(db_path):
    path = Path(db_path).with_suffix(".collector.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CollectorBusy("A local collector already owns this database.") from None
        yield


def worker_active(db_path):
    try:
        with collector_lock(db_path):
            return False
    except CollectorBusy:
        return True


def queue_manual(db, method, moment=None):
    """One waiting or executing request for a given method is enough."""
    if is_postgres(db):
        return db.execute("SELECT trendradar.queue_search(?)", (method,)).fetchone()[0]
    with db:
        cursor = db.execute("""
            INSERT INTO search_runs(method, queued_at, status)
            VALUES (?, ?, 'queued') ON CONFLICT DO NOTHING
        """, (method, stamp(moment)))
    return cursor.rowcount == 1


def reserve_call(db, resource, params, now, run_id=None, protected=0):
    with db:
        db.execute("BEGIN IMMEDIATE")
        cfg = settings(db)
        if cfg["blocked_until"] and cfg["blocked_until"] > stamp(now):
            raise BudgetExhausted(cfg["block_reason"] or "YouTube requests are on hold.")
        if resource == "search" and requests_used(db, now) >= cfg["daily_budget"] - protected:
            raise BudgetExhausted("The local Search Queries budget or reserved allowance is exhausted.")
        return db.execute("""
            INSERT INTO api_requests(run_id, resource, quota_day, requested_at, parameters)
            VALUES (?, ?, ?, ?, ?) RETURNING id
        """, (run_id, resource, quota_day(now), stamp(now), json.dumps(params, sort_keys=True))).fetchone()[0]


def finish_call(db, request_id, at, status, error=None, block_until=None):
    with db:
        db.execute("""
            UPDATE api_requests SET finished_at=?, http_status=?, error=? WHERE id=?
        """, (stamp(at), status, error, request_id))
        if block_until:
            db.execute("""
                UPDATE collector_settings SET blocked_until=?, block_reason=? WHERE id=1
            """, (stamp(block_until), error))


def add_snapshot(db, request_id, row, source):
    db.execute("""
        INSERT INTO engagement_snapshots
            (request_id, video_id, observed_at, source, view_count, like_count, comment_count)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(request_id, video_id) DO NOTHING
    """, (request_id, row["video_id"], row["metadata_updated_at"], source,
          row["view_count"], row["like_count"], row["comment_count"]))


def expire_observations(db, moment=None):
    """Clear the local development cache during explicit worker maintenance."""
    now = moment or datetime.now(UTC)
    cutoff = stamp(now - timedelta(days=RETENTION_DAYS))
    last = settings(db)["last_retention_at"]
    if last and last > stamp(now - timedelta(minutes=15)):
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        last = settings(db)["last_retention_at"]
        if last and last > stamp(now - timedelta(minutes=15)):
            return
        db.execute("""
            UPDATE engagement_snapshots SET view_count=NULL, like_count=NULL, comment_count=NULL, expired_at=?
            WHERE observed_at<=? AND expired_at IS NULL
        """, (stamp(now), cutoff))
        # Keep canonical identities and event links. Expire cached YouTube
        # fields that could not be refreshed, including metrics and thumbnails.
        db.execute("""
            UPDATE videos SET title=NULL, description=NULL, thumbnail_url=NULL,
                channel_name=NULL, channel_id=NULL, published_at=NULL, has_captions=NULL,
                view_count=NULL, like_count=NULL, comment_count=NULL, duration_iso8601=NULL,
                duration_seconds=NULL, availability='expired'
            WHERE availability!='expired' AND (
                metadata_updated_at BETWEEN '1' AND ? OR (metadata_updated_at='' AND collected_at<=?)
            )
        """, (cutoff, cutoff))
        db.execute("""
            UPDATE search_appearances SET channel_id=NULL WHERE observed_at<=? AND channel_id IS NOT NULL
        """, (cutoff,))
        db.execute("""
            UPDATE collector_settings SET last_retention_at=? WHERE id=1
        """, (stamp(now),))


def recover_worker(db, now):
    """A process that owns the lock can close any abandoned running records."""
    with db:
        db.execute("""
            UPDATE search_runs SET status='interrupted', finished_at=?,
                error='Collector stopped before this run finished.', unique_channels=(
                    SELECT count(DISTINCT channel_id) FROM search_appearances WHERE run_id=search_runs.id
                )
            WHERE status='running'
        """, (stamp(now),))
        db.execute("""
            UPDATE api_requests SET finished_at=?, error='Collector stopped before response was recorded.'
            WHERE finished_at IS NULL
        """, (stamp(now),))


def run_parameters(params):
    return json.dumps(params, sort_keys=True)
