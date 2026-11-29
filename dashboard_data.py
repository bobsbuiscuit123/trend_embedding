"""Read small, filtered slices of the discovery database for Streamlit."""
import csv
import io
from datetime import UTC, datetime, timedelta

from discovery_store import APPEARANCES, run_summary, requests_used, settings, stamp
from postgres import is_postgres

VIDEO_SORTS = {
    "Publication date": "julianday(v.published_at) DESC",
    "First discovered": "v.first_discovered_at DESC",
    "Last seen": "v.last_seen_at DESC",
    "Latest views": "v.view_count DESC NULLS LAST",
    "Likes": "v.like_count DESC NULLS LAST",
    "Comments": "v.comment_count DESC NULLS LAST",
    "Duration": "v.duration_seconds DESC NULLS LAST",
    "Appearances": "appearance_count DESC",
    "Title": "v.title COLLATE NOCASE",
}
def video_select(db):
    if is_postgres(db):
        methods = "string_agg(method, ', ' ORDER BY method)"
        categories = "string_agg(DISTINCT d.category, ', ')"
        queries = "string_agg(DISTINCT d.search_query, ', ')"
    else:
        methods, categories, queries = "group_concat(method, ', ')", "group_concat(DISTINCT d.category)", "group_concat(DISTINCT d.search_query)"
    return f"""
SELECT v.*,
    (SELECT count(*) FROM search_appearances a WHERE a.video_id=v.video_id) AS appearance_count,
    (SELECT {methods} FROM (
        SELECT DISTINCT r.method FROM search_appearances a JOIN search_runs r ON r.id=a.run_id
        WHERE a.video_id=v.video_id ORDER BY r.method
    ) ordered_methods) AS methods,
    (SELECT {categories} FROM discoveries d WHERE d.video_id=v.video_id) AS legacy_categories,
    (SELECT {queries} FROM discoveries d WHERE d.video_id=v.video_id) AS legacy_queries
FROM videos v
"""


def video_filters(filters, now, db=None):
    clauses, values = [], []
    contains = "strpos" if is_postgres(db) else "instr"
    date_compare = "{}" if is_postgres(db) else "julianday({})"

    def add(condition, *args):
        clauses.append(condition)
        values.extend(args)

    if term := filters.get("keyword", "").strip().casefold():
        add(f"""({contains}(lower(coalesce(v.title,'')), ?)>0 OR {contains}(lower(coalesce(v.description,'')), ?)>0
            OR {contains}(lower(coalesce(v.channel_name,'')), ?)>0 OR {contains}(lower(v.video_id), ?)>0)""", *[term]*4)
    if channel := filters.get("channel", "").strip().casefold():
        add(f"({contains}(lower(coalesce(v.channel_name,'')), ?)>0 OR {contains}(lower(coalesce(v.channel_id,'')), ?)>0)",
            channel, channel)
    if start := filters.get("published_after"):
        add(date_compare.format("v.published_at") + ">=" + date_compare.format("?"), start)
    if end := filters.get("published_before"):
        add(date_compare.format("v.published_at") + "<" + date_compare.format("?"), end)
    if filters.get("min_views") is not None:
        add("v.view_count>=?", filters["min_views"])
    if filters.get("max_views") is not None:
        add("v.view_count<=?", filters["max_views"])
    if filters.get("max_age_hours") is not None:
        add(date_compare.format("v.published_at") + ">=" + date_compare.format("?"), stamp(now - timedelta(hours=filters["max_age_hours"])))
    if filters.get("min_age_hours") is not None:
        add(date_compare.format("v.published_at") + "<=" + date_compare.format("?"), stamp(now - timedelta(hours=filters["min_age_hours"])))
    if kinds := filters.get("shorts", ()):
        add("v.shorts_status IN (" + ",".join("?" for _ in kinds) + ")", *kinds)

    methods = filters.get("methods", ())
    appearance = filters.get("appearance")
    if methods or appearance in ("New", "Rediscovered"):
        match = ["a.video_id=v.video_id"]
        params = []
        if methods:
            match.append("r.method IN (" + ",".join("?" for _ in methods) + ")")
            params.extend(methods)
        if appearance in ("New", "Rediscovered"):
            match.append("a.is_new=?")
            params.append(int(appearance == "New"))
        add("EXISTS (SELECT 1 FROM search_appearances a JOIN search_runs r ON r.id=a.run_id WHERE "
            + " AND ".join(match) + ")", *params)
    legacy = []
    params = []
    for key, column in (("legacy_category", "d.category"), ("legacy_query", "d.search_query")):
        if filters.get(key):
            legacy.append(f"{column}=?")
            params.append(filters[key])
    if legacy:
        add("EXISTS (SELECT 1 FROM discoveries d WHERE d.video_id=v.video_id AND "
            + " AND ".join(legacy) + ")", *params)
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), values


def videos_page(db, filters, now, sort, limit, offset):
    where, values = video_filters(filters, now, db)
    sort_sql = video_sort(db, sort)
    count = db.execute("SELECT count(*) FROM videos v" + where, values).fetchone()[0]
    rows = db.execute(video_select(db) + where + f" ORDER BY {sort_sql}, v.video_id LIMIT ? OFFSET ?",
                      (*values, limit, offset))
    return count, [dict(row) for row in rows]


def export_videos(db, filters, now, sort):
    where, values = video_filters(filters, now, db)
    cursor = db.execute(video_select(db) + where + f" ORDER BY {video_sort(db, sort)}, v.video_id", values)
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow([column[0] for column in cursor.description])
    writer.writerows(cursor)
    return buffer.getvalue().encode("utf-8")


def video_sort(db, sort):
    if is_postgres(db) and sort == "Publication date":
        return "v.published_at DESC NULLS LAST"
    if is_postgres(db) and sort == "Title":
        return "lower(v.title) NULLS LAST"
    return VIDEO_SORTS[sort]


def overview(db, now, today_start):
    summary = dict(db.execute("""
        SELECT count(*) videos, count(DISTINCT channel_id) channels,
            count(*) FILTER (WHERE first_discovered_at>=?) today,
            count(*) FILTER (WHERE first_discovered_at>=?) last_24h,
            (SELECT count(*) FROM search_appearances) appearances,
            (SELECT max(finished_at) FROM search_runs WHERE status='success') last_success
        FROM videos
    """, (stamp(today_start), stamp(now - timedelta(days=1)))).fetchone())
    cfg = settings(db)
    used = requests_used(db, now)
    summary.update(used=used, remaining=max(0, cfg["daily_budget"]-used))
    return summary


def history_page(db, methods, status, limit, offset):
    conditions = []
    params = []
    if methods:
        conditions.append("method IN (" + ",".join("?" for _ in methods) + ")")
        params.extend(methods)
    if status:
        conditions.append("status=?")
        params.append(status)
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    total = db.execute("SELECT count(*) FROM search_runs" + where, params).fetchone()[0]
    query = "SELECT * FROM (" + run_summary(db) + ") runs" + where + " ORDER BY id DESC LIMIT ? OFFSET ?"
    rows = db.execute(query, (*params, limit, offset))
    return total, [dict(row) for row in rows]


def appearance_rows(db, *, video_id=None, run_id=None, limit=100, offset=0):
    # A selected result always resolves back to its canonical video by ID.
    if video_id is not None:
        where, value, order = "a.video_id=?", video_id, "observed_at, run_id, rank"
    else:
        where, value, order = "a.run_id=?", run_id, "rank"
    count = db.execute(f"SELECT count(*) FROM search_appearances a WHERE {where}", (value,)).fetchone()[0]
    base = "SELECT h.*, v.title, v.video_url FROM (" + APPEARANCES + " WHERE " + where
    ordering = ", ".join("h." + field for field in order.split(", "))
    query = (base + f" ORDER BY {order} LIMIT ? OFFSET ?) h JOIN videos v ON v.video_id=h.video_id"
             f" ORDER BY {ordering}")
    return count, [dict(row) for row in db.execute(query, (value, limit, offset))]


def daily_activity(db, start, timezone):
    # SQLite groups the events using the same day boundary shown by the UI.
    def day(value):
        return datetime.fromisoformat(value).astimezone(timezone).date().isoformat()

    if is_postgres(db):
        discovered_day = "to_char(first_discovered_at AT TIME ZONE ?, 'YYYY-MM-DD')"
        observed_day = "to_char(observed_at AT TIME ZONE ?, 'YYYY-MM-DD')"
        params = (str(timezone), stamp(start), str(timezone), stamp(start))
    else:
        db.create_function("display_day", 1, day, deterministic=True)
        discovered_day, observed_day = "display_day(first_discovered_at)", "display_day(observed_at)"
        params = (stamp(start), stamp(start))
    return [dict(row) for row in db.execute(f"""
        WITH new AS (
            SELECT {discovered_day} AS activity_day, count(*) new_videos
            FROM videos WHERE first_discovered_at>=? GROUP BY activity_day
        ), appearances AS (
            SELECT {observed_day} AS activity_day, count(*) appearances, count(DISTINCT channel_id) channels
            FROM search_appearances WHERE observed_at>=? GROUP BY activity_day
        ), dates AS (SELECT activity_day FROM new UNION SELECT activity_day FROM appearances)
        SELECT d.activity_day AS day, coalesce(n.new_videos, 0) new_videos, coalesce(a.appearances, 0) appearances,
            coalesce(a.channels, 0) channels
        FROM dates d LEFT JOIN new n ON n.activity_day=d.activity_day
        LEFT JOIN appearances a ON a.activity_day=d.activity_day ORDER BY d.activity_day
    """, params)]


def method_activity(db, start):
    return [dict(row) for row in db.execute("""
        SELECT method, CAST(sum(new_videos) AS bigint) new_videos, CAST(sum(rediscovered) AS bigint) rediscovered,
            CAST(sum(search_calls) AS bigint) requests, round(1.0*sum(new_videos)/nullif(sum(search_calls),0), 2) new_per_call
        FROM (""" + run_summary(db) + """) runs WHERE started_at>=? GROUP BY method ORDER BY method
    """, (stamp(start),))]


def pagination_activity(db, start):
    return [dict(row) for row in db.execute("""
        SELECT r.method, p.page_number, count(*) pages, sum(p.results_returned) occurrences,
            sum(p.new_ids_in_run) new_in_run, sum(p.new_videos) new_videos,
            round(avg(p.new_videos), 2) avg_new
        FROM search_pages p JOIN search_runs r ON r.id=p.run_id
        WHERE p.observed_at>=? GROUP BY r.method, p.page_number ORDER BY r.method, p.page_number
    """, (stamp(start),))]


def age_summary(db, start):
    return db.execute("""
        WITH ages AS (
            SELECT age_seconds, row_number() OVER (ORDER BY age_seconds) pos, count(*) OVER () n
            FROM search_appearances WHERE is_new=1 AND age_seconds>=0 AND observed_at>=?
        )
        SELECT count(*) sample_size, avg(age_seconds)/3600.0 average_hours,
            avg(age_seconds) FILTER (WHERE pos IN ((n+1)/2,(n+2)/2))/3600.0 median_hours
        FROM ages
    """, (stamp(start),)).fetchone()


def visibility_summary(db, start):
    return db.execute("""
        WITH videos_seen AS (
            SELECT a.video_id, count(DISTINCT r.method) methods, count(*) hits
            FROM search_appearances a JOIN search_runs r ON r.id=a.run_id
            WHERE a.observed_at>=? GROUP BY a.video_id
        )
        SELECT count(*) unique_videos, coalesce(sum(hits),0) occurrences,
            count(*) FILTER (WHERE methods>1) across_methods
        FROM videos_seen
    """, (stamp(start),)).fetchone()


def view_distribution(db, start):
    return [dict(row) for row in db.execute("""
        WITH values_observed AS (
            SELECT view_count, CASE
                 WHEN view_count<1000 THEN 0 WHEN view_count<10000 THEN 1
                 WHEN view_count<100000 THEN 2 WHEN view_count<1000000 THEN 3 ELSE 4 END bucket
            FROM engagement_snapshots WHERE view_count IS NOT NULL AND observed_at>=?
        )
        SELECT bucket, count(*) observations FROM values_observed GROUP BY bucket ORDER BY bucket
    """, (stamp(start),))]
