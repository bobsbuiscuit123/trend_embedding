# This file handles the local SQLite database and shared CSV export code.
# The collector writes through it, and the dashboard uses it to read videos.
import csv
import io
import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from discovery_store import add_snapshot, migrate, stamp
from postgres import dashboard_url, open_postgres

# Build paths from this file so they work from any terminal folder.
ROOT = Path(__file__).resolve().parent
DATABASE_PATH = ROOT / "data" / "trendradar.sqlite3"
EXPORT_PATH = ROOT / "exports" / "videos.csv"
# The explorer includes videos YouTube confirms and short-duration candidates.
SHORTS_STATUSES = ("confirmed_short", "shorts_candidate")

# These names are shared by the SQL write and the CSV header. The export
# adds the first category and query, plus the full list of discoveries.
VIDEO_FIELDS = (
    "video_id", "video_url", "title", "description", "transcript",
    "transcript_status", "has_captions", "thumbnail_url", "channel_name",
    "channel_id", "published_at", "collected_at", "metadata_updated_at",
    "view_count", "like_count", "comment_count", "duration_iso8601",
    "duration_seconds", "shorts_status",
)
CSV_FIELDS = (*VIDEO_FIELDS, "category", "search_query", "discoveries")

# A schema describes the tables and the rules for their data.
# "videos" has one row per YouTube ID. "discoveries" gives each search that
# found a video its own row so several searches can point to the same video.
# The foreign key links the tables and removes discoveries with their video.
SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    video_id TEXT PRIMARY KEY NOT NULL,
    video_url TEXT NOT NULL,
    title TEXT,
    description TEXT,
    transcript TEXT,
    transcript_status TEXT NOT NULL,
    has_captions INTEGER CHECK (has_captions IN (0, 1)),
    thumbnail_url TEXT,
    channel_name TEXT,
    channel_id TEXT,
    published_at TEXT,
    collected_at TEXT NOT NULL,
    metadata_updated_at TEXT NOT NULL,
    view_count INTEGER,
    like_count INTEGER,
    comment_count INTEGER,
    duration_iso8601 TEXT,
    duration_seconds INTEGER,
    shorts_status TEXT NOT NULL CHECK (
        shorts_status IN ('confirmed_short', 'shorts_candidate', 'regular', 'unknown')
    )
);

CREATE TABLE IF NOT EXISTS discoveries (
    video_id TEXT NOT NULL REFERENCES videos(video_id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    search_query TEXT NOT NULL,
    discovered_at TEXT NOT NULL,
    PRIMARY KEY (video_id, category, search_query)
);
"""

# An upsert inserts a new video or updates an existing one in a single SQL
# statement. Keep the original ID and collection time. The time check lets
# newer metadata win when two requests overlap.
UPDATE_FIELDS = tuple(
    field for field in VIDEO_FIELDS
    if field not in {"video_id", "collected_at", "published_at", "transcript", "transcript_status"}
)
UPSERT_VIDEO = f"""
INSERT INTO videos ({", ".join(VIDEO_FIELDS)}, first_discovered_at, last_seen_at)
VALUES ({", ".join(":" + field for field in VIDEO_FIELDS)}, :collected_at, :collected_at)
ON CONFLICT (video_id) DO UPDATE SET
    {", ".join(f"{field} = excluded.{field}" for field in UPDATE_FIELDS)},
    published_at=coalesce(excluded.published_at, videos.published_at),
    transcript_status=CASE WHEN videos.transcript IS NULL THEN excluded.transcript_status ELSE videos.transcript_status END,
    availability='available'
WHERE videos.metadata_updated_at IS NULL OR excluded.metadata_updated_at >= videos.metadata_updated_at
"""


def utc_timestamp(moment=None):
    # Use a consistent timestamp format. This lets SQLite compare collection
    # times by sorting the UTC date and time as text.
    return stamp(moment)


@contextmanager
def open_database(path=None):
    # An explicit path always selects local SQLite for development and tests.
    if path is None and (url := dashboard_url(ROOT)):
        with open_postgres(url) as db:
            yield db
        return
    # Create the data folder on the first run. The timeout allows a brief
    # wait if the collector and dashboard need the database at the same time.
    path = Path(path) if path is not None else DATABASE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    # With this setting, columns can be read by name, like row["video_id"].
    db.row_factory = sqlite3.Row
    try:
        # Turn on the rules linking the tables and clear deleted data from
        # the space it occupied in the database.
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA secure_delete = ON")
        # Apply additive migrations once. Opening the database never deletes videos.
        migrate(db, SCHEMA)
        # Give the caller the connection for the duration of its "with" block.
        yield db
    finally:
        db.close()


def video_ids(db):
    # Count the videos that qualify for the explorer or need a refresh.
    rows = db.execute("""
        SELECT video_id
        FROM videos
        WHERE shorts_status IN (?, ?) AND availability='available'
        ORDER BY video_id
    """, SHORTS_STATUSES)
    return [row["video_id"] for row in rows]


def save_search_page(db, videos, category, query, target, request_id=None):
    # Reserve write access before counting videos. The page's changes commit
    # together so the metadata and discovery rows stay in sync.
    with db:
        db.execute("BEGIN IMMEDIATE")
        known_ids = set(video_ids(db))
        previous_count = len(known_ids)
        for video in videos:
            # Skip regular videos and videos whose duration is unknown.
            if video["shorts_status"] not in SHORTS_STATUSES:
                continue
            video_id = video["video_id"]
            # The target caps new videos. A known video can still get fresher
            # metadata or an additional discovery through this search.
            if video_id not in known_ids and len(known_ids) >= target:
                continue
            saved = db.execute(UPSERT_VIDEO, video)
            if saved.rowcount == 0 and video_id not in known_ids:
                continue
            # Save this search once per video and category, even on a rerun.
            db.execute(
                """
                INSERT INTO discoveries (video_id, category, search_query, discovered_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (video_id, category, search_query) DO NOTHING
                """,
                (video_id, category, query, video["metadata_updated_at"]),
            )
            if request_id is not None:
                add_snapshot(db, request_id, video, "rediscovery" if video_id in known_ids else "initial_discovery")
            seen = video["metadata_updated_at"]
            db.execute("UPDATE videos SET last_seen_at=? WHERE video_id=? AND (last_seen_at IS NULL OR last_seen_at<?)",
                       (seen, video_id, seen))
            known_ids.add(video_id)
    # The collector displays how many were added and the new total.
    return len(known_ids) - previous_count, len(known_ids)


def save_refreshed_batch(db, requested_ids, videos, requested_at, request_id=None):
    returned_ids = {video["video_id"] for video in videos}
    with db:
        db.execute("BEGIN IMMEDIATE")
        # An unavailable video keeps its identity and all earlier observations.
        for video in videos:
            if db.execute("SELECT 1 FROM videos WHERE video_id=?", (video["video_id"],)).fetchone():
                db.execute(UPSERT_VIDEO, video)
                if request_id is not None:
                    add_snapshot(db, request_id, video, "metadata_refresh")
        removed = db.executemany(
            "UPDATE videos SET availability='unavailable' WHERE video_id=? AND metadata_updated_at<=?",
            ((video_id, requested_at) for video_id in requested_ids if video_id not in returned_ids),
        ).rowcount
    return removed


def read_videos(db):
    # The dashboard and CSV use the same filter as the collector.
    # A left join keeps a video in the results even if it has no discovery row.
    rows = db.execute("""
        SELECT v.*, d.category, d.search_query
        FROM videos AS v
        LEFT JOIN discoveries AS d ON d.video_id = v.video_id
        WHERE v.shorts_status IN (?, ?) AND v.availability='available' AND v.metadata_updated_at>?
        ORDER BY v.published_at DESC, v.video_id, d.discovered_at, d.rowid
    """, (*SHORTS_STATUSES, utc_timestamp(datetime.now(UTC) - timedelta(days=30))))
    # The join returns one row per search match. Group them by video ID so
    # the dashboard and CSV each get one record per video.
    records = {}
    for row in rows:
        video_id = row["video_id"]
        if video_id not in records:
            record = dict(row)
            # SQLite stores booleans as 0 or 1. Keep a missing flag as unknown.
            if record["has_captions"] is not None:
                record["has_captions"] = bool(record["has_captions"])
            record["discoveries"] = []
            records[video_id] = record
        # Keep each category paired with the search that supplied it.
        if row["search_query"] is not None:
            records[video_id]["discoveries"].append(
                {"category": row["category"], "search_query": row["search_query"]}
            )
    return list(records.values())


def csv_bytes(records):
    # Build the CSV in memory so the terminal can save it and the browser
    # can download it using the same column order and encoding.
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=CSV_FIELDS, extrasaction="ignore")
    writer.writeheader()
    # Store the list of discoveries as JSON inside one CSV cell. This keeps
    # the category and query pairs together with their original text.
    for record in records:
        writer.writerow({
            **record,
            "discoveries": json.dumps(record["discoveries"], ensure_ascii=False),
        })
    return output.getvalue().encode("utf-8")
