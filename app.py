"""Local dashboard for YouTube discovery and collection history."""
import json
import math
import sqlite3
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import altair as alt
import pandas as pd
import streamlit as st

import dashboard_data as data
import storage
from discovery import METHODS, current_slot, next_slots
from discovery_store import next_reset, queue_manual, requests_used, settings, stamp, worker_active
from postgres import DatabaseUnavailable, is_postgres

PAGES = ("Overview", "Video Explorer", "Search History", "Discovery Analytics", "Collection Controls")
ZONES = ("UTC", "America/Chicago", "America/Los_Angeles", "America/New_York", "Europe/London", "Asia/Kolkata")
SHORTS = {
    "confirmed_short": "Confirmed Short",
    "shorts_candidate": "Shorts candidate",
    "regular": "Other short-duration video",
    "unknown": "Duration unverified",
}
PAGE_SIZE = 50
METHOD_COLORS = ["#13765F", "#315C9E", "#9B542E"]


def number(value):
    return f"{value:,}" if value is not None else "—"


def display_time(value, tz):
    if not value:
        return "—"
    value = datetime.fromisoformat(value) if isinstance(value, str) else value
    return value.astimezone(tz).strftime("%b %d, %Y · %H:%M:%S %Z")


def times(frame, columns, tz):
    # Use real datetimes so sorting the table is chronological.
    for field in columns:
        frame[field] = pd.to_datetime(frame[field], utc=True, format="ISO8601", errors="coerce").dt.tz_convert(tz)
    return frame


def datetime_columns(columns, tz):
    return {
        key: st.column_config.DatetimeColumn(label, format="MMM DD, YYYY HH:mm:ss", timezone=str(tz))
        for key, label in columns.items()
    }


def metrics(items):
    for col, (label, value) in zip(st.columns(len(items)), items):
        col.metric(label, value, border=True)


def live_status(db, now):
    cfg = settings(db)
    if is_postgres(db):
        if cfg["paused"]:
            return "Paused"
        if cfg["blocked_until"] and cfg["blocked_until"] > stamp(now):
            return "On hold"
        latest = db.execute("SELECT started_at,status FROM cloud_jobs WHERE mode='due' ORDER BY started_at DESC LIMIT 1").fetchone()
        if not latest:
            return "Awaiting schedule"
        if datetime.fromisoformat(latest["started_at"]) < now - timedelta(minutes=70):
            return "Schedule delayed"
        return {"running": "Collecting", "failed": "Last job failed", "partial": "Last job incomplete",
                "storage_hold": "Storage hold", "interrupted": "Last job interrupted"}.get(latest["status"], "Scheduled")
    active = worker_active(storage.DATABASE_PATH)
    if not active:
        return "Stopped"
    if cfg["paused"]:
        return "Paused"
    if cfg["blocked_until"] and cfg["blocked_until"] > stamp(now):
        return "On hold"
    if cfg["worker_mode"] == "scheduler":
        return "Running"
    return "Manual collection"


def show_schedule(db, now, tz):
    cols = st.columns(3)
    for col, (key, due) in zip(cols, next_slots(db, now).items()):
        with col.container(border=True):
            st.markdown(f"**{key} · {METHODS[key].name}**")
            if is_postgres(db):
                # Actions triggers seven minutes after each UTC slot boundary.
                arrival = max(due, current_slot(now - timedelta(minutes=7), "A") + timedelta(minutes=30))
                st.write(f"Expected {display_time(arrival + timedelta(minutes=7), tz)}")
                last = db.execute("SELECT max(started_at) FROM search_runs WHERE method=?", (key,)).fetchone()[0]
                st.caption(f"Last run · {display_time(last, tz)}")
            else:
                st.write("Due now" if due <= now else display_time(due, tz))


def activity_chart(rows, series, y_label):
    if not rows:
        st.info("Collection activity will appear after videos are recorded.")
        return
    frame = pd.DataFrame(rows).melt("day", value_vars=list(series), var_name="metric", value_name="count")
    frame["metric"] = frame["metric"].map(series)
    chart = alt.Chart(frame).mark_bar(cornerRadiusTopLeft=4, cornerRadiusTopRight=4).encode(
        x=alt.X("day:O", title=None, axis=alt.Axis(labelAngle=-25)),
        xOffset="metric:N", y=alt.Y("count:Q", title=y_label),
        color=alt.Color("metric:N", title=None, scale=alt.Scale(range=METHOD_COLORS)),
        tooltip=[alt.Tooltip("day:O", title="Date"), alt.Tooltip("metric:N", title="Metric"),
                 alt.Tooltip("count:Q", title="Count", format=",")],
    )
    st.altair_chart(chart, width="stretch")


def show_overview(db, now, tz):
    st.title("Overview")
    source = "GitHub Actions collection" if is_postgres(db) else "Local collection"
    st.caption(f"YouTube Data API · {source} · {tz}")
    today = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    summary = data.overview(db, now, today)
    metrics([
        ("Unique videos", number(summary["videos"])), ("Search appearances", number(summary["appearances"])),
        ("Known channels", number(summary["channels"])), ("New today", number(summary["today"])),
    ])
    metrics([
        ("New in the last 24 hours", number(summary["last_24h"])), ("Search calls today · Pacific", number(summary["used"])),
        ("Estimated calls left", number(summary["remaining"])), ("Collector", live_status(db, now)),
    ])
    st.caption(f"Last successful search  ·  {display_time(summary['last_success'], tz)}")
    st.subheader("Upcoming searches")
    show_schedule(db, now, tz)
    st.subheader("Collection activity")
    activity_chart(data.daily_activity(db, today - timedelta(days=13), tz),
                   {"new_videos": "New unique videos", "appearances": "Search appearances"}, "Records")


def page_number(label, total, key, size=PAGE_SIZE):
    pages = max(1, math.ceil(total / size))
    page = st.number_input(label, min_value=1, max_value=pages, key=key)
    st.caption(f"{number(total)} matched · Page {page} of {pages}")
    return (page - 1) * size


def select_row(frame, key, column_order, column_config, height=410):
    event = st.dataframe(
        frame, key=key, column_order=column_order, column_config=column_config,
        hide_index=True, width="stretch", height=height, on_select="rerun", selection_mode="single-row",
    )
    chosen = event.selection.rows
    return frame.iloc[chosen[0]] if chosen and 0 <= chosen[0] < len(frame) else None


def show_videos(db, now, tz):
    st.title("Video Explorer")
    st.caption("YouTube video metadata · One row per video. Select a row to open its discovery history.")
    a, b, c = st.columns([2, 1, 1])
    filters = {
        "keyword": a.text_input("Search videos", placeholder="Title, description, channel, or ID"),
        "channel": b.text_input("Channel", placeholder="Name or channel ID"),
        "methods": c.multiselect("Search method", tuple(METHODS)),
    }
    with st.expander("More filters"):
        a, b, c = st.columns(3)
        dates = a.date_input("Published dates", value=(), max_value=now.astimezone(tz).date())
        if isinstance(dates, tuple) and dates:
            start = datetime.combine(dates[0], datetime.min.time(), tz)
            end = datetime.combine((dates[-1] + timedelta(days=1)), datetime.min.time(), tz)
            filters.update(published_after=stamp(start), published_before=stamp(end))
        filters["shorts"] = b.multiselect("Shorts classification", tuple(SHORTS), format_func=SHORTS.get)
        filters["appearance"] = c.selectbox("Search appearance", ("Any", "New", "Rediscovered"))
        a, b, c, d = st.columns(4)
        filters["min_views"] = a.number_input("Minimum views", min_value=0, value=None)
        filters["max_views"] = b.number_input("Maximum views", min_value=0, value=None)
        filters["min_age_hours"] = c.number_input("Minimum video age (hours)", min_value=0, value=None)
        filters["max_age_hours"] = d.number_input("Maximum video age (hours)", min_value=0, value=None)
        a, b = st.columns(2)
        categories = [r[0] for r in db.execute("SELECT DISTINCT category FROM discoveries ORDER BY category")]
        queries = [r[0] for r in db.execute("SELECT DISTINCT search_query FROM discoveries ORDER BY search_query")]
        filters["legacy_category"] = a.selectbox("Legacy category", categories, index=None)
        filters["legacy_query"] = b.selectbox("Legacy query", queries, index=None)
    sort = st.selectbox("Sort all matching videos by", tuple(data.VIDEO_SORTS))
    total, _ = data.videos_page(db, filters, now, sort, 0, 0)
    if not total:
        st.info("No videos match these filters.")
        return
    key = str(hash((str(filters), sort)))
    offset = page_number("Video page", total, "videos-page-" + key)
    _, rows = data.videos_page(db, filters, now, sort, PAGE_SIZE, offset)
    if not rows:
        st.info("The collection changed. Refresh the page to see current results.")
        return

    def filtered_csv():
        # Streamlit calls this only when the user downloads the export.
        with storage.open_database() as export_db:
            return data.export_videos(export_db, filters, now, sort)

    st.download_button("Export filtered CSV", filtered_csv, "trendradar-videos.csv", "text/csv",
                       icon=":material/download:", on_click="ignore")
    frame = times(pd.DataFrame(rows), ["published_at", "first_discovered_at", "last_seen_at", "metadata_updated_at"], tz)
    frame["title"] = frame["title"].fillna(frame["video_id"])
    frame["shorts_status"] = frame["shorts_status"].map(SHORTS)
    frame["first_search_method"] = frame["first_search_method"].fillna("Legacy")
    order = ["thumbnail_url", "title", "video_url", "channel_name", "published_at", "first_discovered_at",
             "view_count", "like_count", "comment_count", "duration_seconds", "appearance_count",
             "first_search_method", "methods", "last_seen_at", "shorts_status", "availability"]
    config = {
        "thumbnail_url": st.column_config.ImageColumn("Thumbnail", width=95),
        "title": st.column_config.TextColumn("Video", width=320),
        "video_url": st.column_config.LinkColumn("YouTube", display_text="Watch"),
        "channel_name": "Channel", "appearance_count": "Appearances", "first_search_method": "First search",
        "methods": "Search methods", "shorts_status": "Shorts status", "availability": "Metadata",
        **{field: st.column_config.NumberColumn(label, format="localized") for field, label in
           {"view_count": "Views", "like_count": "Likes", "comment_count": "Comments",
            "duration_seconds": "Duration (s)"}.items()},
        **datetime_columns({"published_at": "Published", "first_discovered_at": "First discovered",
                            "last_seen_at": "Last seen"}, tz),
    }
    active = select_row(frame, "video-grid-" + key + str(offset), order, config)
    if active is not None:
        record = next(row for row in rows if row["video_id"] == active["video_id"])
        show_video_detail(db, record, tz)


def show_video_detail(db, record, tz):
    video_id = record["video_id"]
    st.divider()
    st.subheader(record["title"] or video_id)
    thumbnail, details = st.columns([1, 2])
    with thumbnail:
        if record["thumbnail_url"]:
            st.image(record["thumbnail_url"], width="stretch")
        else:
            st.caption("Thumbnail unavailable")
        st.link_button("Watch on YouTube", record["video_url"], icon=":material/open_in_new:")
    with details:
        st.write(record["channel_name"] or "Channel unavailable")
        st.caption(f"Published · {display_time(record['published_at'], tz)}")
        st.caption(f"First discovered · {display_time(record['first_discovered_at'], tz)}")
        st.caption(f"Latest metadata · {display_time(record['metadata_updated_at'], tz)}")
        if record["availability"] != "available":
            st.info(f"Video metadata is {record['availability']}. Discovery events are shown below.")
        metrics([(label, number(record[field])) for label, field in
                 (("Views", "view_count"), ("Likes", "like_count"), ("Comments", "comment_count"))])
    timeline, engagement, about = st.tabs(["Discovery timeline", "Engagement history", "Video information"])
    with timeline:
        show_timeline(db, video_id, tz)
    with engagement:
        show_engagement(db, video_id, tz)
    with about:
        st.text(record["description"] or "No description available.")
        metadata = [
            ("YouTube ID", video_id), ("Channel ID", record["channel_id"]),
            ("Last search appearance", display_time(record["last_seen_at"], tz)),
            ("Duration", record["duration_iso8601"]), ("Shorts status", SHORTS[record["shorts_status"]]),
            ("Caption flag", {0: "Unavailable", 1: "Available"}.get(record["has_captions"], "Unknown")),
        ]
        st.table(pd.DataFrame([(label, value or "—") for label, value in metadata], columns=["Field", "Value"]),
                 hide_index=True)
        if record["transcript"]:
            st.text(record["transcript"])
        elif record["has_captions"]:
            st.info("YouTube reports captions for this video. A transcript is unavailable through this API key.")
        else:
            st.caption("No transcript is stored.")
        legacy = [dict(row) for row in db.execute("""
            SELECT category, search_query FROM discoveries WHERE video_id=? ORDER BY discovered_at
        """, (video_id,))]
        if legacy:
            st.subheader("Legacy searches")
            st.dataframe(legacy, column_config={"category": "Category", "search_query": "Search query"}, hide_index=True)


def appearance_table(rows, tz, with_video=False):
    frame = times(pd.DataFrame(rows), ["observed_at", "measured_at"], tz)
    frame["age_hours"] = frame["age_seconds"] / 3600
    frame["discovery"] = frame["is_new"].map({1: "New", 0: "Rediscovered"})
    columns = ["rank", "page_number", "method", "observed_at", "age_hours", "discovery",
               "view_count", "like_count", "comment_count", "measured_at"]
    if with_video:
        frame["title"] = frame["title"].fillna(frame["video_id"])
        columns[2:2] = ["title", "video_id", "video_url"]
    st.dataframe(
        frame, column_order=columns, hide_index=True, height=375, width="stretch",
        column_config={
            "rank": "API rank", "page_number": "Page", "method": "Search", "discovery": "Discovery",
            "age_hours": st.column_config.NumberColumn("Upload age (h)", format="%.1f"),
            "view_count": "Observed views", "like_count": "Observed likes", "comment_count": "Observed comments",
            "title": "Current title", "video_id": "Video ID", "video_url": st.column_config.LinkColumn("YouTube", display_text="Watch"),
            **datetime_columns({"observed_at": "Search time", "measured_at": "Metrics measured"}, tz),
        },
    )


def show_timeline(db, video_id, tz):
    total, _ = data.appearance_rows(db, video_id=video_id, limit=0)
    if not total:
        st.info("This video has no recorded A/B/C appearances yet. Legacy queries are listed in Video information.")
        return
    offset = page_number("Timeline page", total, f"timeline-{video_id}")
    _, rows = data.appearance_rows(db, video_id=video_id, limit=PAGE_SIZE, offset=offset)
    if not rows:
        return
    appearance_table(rows, tz)
    st.caption("API rank is the returned position. Metrics are measured separately during that search run.")
    visibility = [dict(row) for row in db.execute("""
        SELECT r.method, count(*) count FROM search_appearances a JOIN search_runs r ON r.id=a.run_id
        WHERE a.video_id=? GROUP BY r.method
    """, (video_id,))]
    by_method = {row["method"]: row["count"] for row in visibility}
    metrics([(f"Search {method} appearances", number(by_method.get(method, 0))) for method in METHODS])
    points = pd.DataFrame([dict(row) for row in db.execute("""
        SELECT a.observed_at, a.rank, r.method FROM search_appearances a JOIN search_runs r ON r.id=a.run_id
        WHERE a.video_id=? ORDER BY a.observed_at, a.rank
    """, (video_id,))])
    plot_time(points, tz)
    chart = alt.Chart(points).mark_point(filled=True, size=70).encode(
        x=alt.X("plot_time:T", title=str(tz)),
        y=alt.Y("rank:Q", title="API result rank", scale=alt.Scale(reverse=True, zero=False)),
        color=alt.Color("method:N", title="Search", scale=alt.Scale(domain=list(METHODS), range=METHOD_COLORS)),
        tooltip=[alt.Tooltip("label:N", title="Search time"), "method:N", "rank:Q"],
    ).interactive()
    st.altair_chart(chart, width="stretch")


def plot_time(frame, tz):
    local = pd.to_datetime(frame["observed_at"], utc=True, format="ISO8601").dt.tz_convert(tz)
    frame["plot_time"] = local.dt.tz_localize(None)
    frame["label"] = local.dt.strftime("%b %d, %Y %H:%M:%S %Z")


def show_engagement(db, video_id, tz):
    rows = [dict(row) for row in db.execute("""
        SELECT observed_at, view_count, like_count, comment_count, source, expired_at
        FROM engagement_snapshots WHERE video_id=? ORDER BY observed_at, request_id
    """, (video_id,))]
    if not rows:
        st.info("No timestamped engagement measurements are available for this video.")
        return
    frame = pd.DataFrame(rows)
    plot_time(frame, tz)
    for field, label in (("view_count", "Views"), ("like_count", "Likes"), ("comment_count", "Comments")):
        if not frame[field].notna().any():
            st.caption(f"{label} · No retained observations")
            continue
        chart = alt.Chart(frame).mark_line(point=True, invalid="break-paths-show-domains").encode(
            x=alt.X("plot_time:T", title=str(tz)), y=alt.Y(f"{field}:Q", title=label, scale=alt.Scale(zero=False)),
            tooltip=[alt.Tooltip("label:N", title="Measured"), alt.Tooltip(f"{field}:Q", title=label, format=","),
                     alt.Tooltip("source:N", title="Source")],
        ).properties(height=145).interactive()
        st.altair_chart(chart, width="stretch")
    st.caption("Points are actual YouTube observations. Missing and expired metrics remain blank.")


def show_history(db, tz):
    st.title("Search History")
    controls = st.columns(2)
    methods = controls[0].multiselect("Search method", tuple(METHODS), key="history-methods")
    status = controls[1].selectbox("Status", ("success", "partial", "failed", "skipped", "interrupted", "queued", "running"), index=None)
    total, _ = data.history_page(db, methods, status, 0, 0)
    if not total:
        st.info("No matching search executions. Start the collector or queue a search in Collection Controls.")
        return
    key = str(hash((tuple(methods), status)))
    offset = page_number("Search page", total, "search-page-" + key)
    _, rows = data.history_page(db, methods, status, PAGE_SIZE, offset)
    if not rows:
        return
    frame = times(pd.DataFrame(rows), ["started_at", "window_after", "window_before"], tz)
    columns = ["id", "method", "started_at", "status", "window_after", "window_before", "sort_order",
               "search_calls", "metadata_calls", "pages", "results", "new_videos", "rediscovered",
               "channels", "duration_seconds", "error"]
    config = {
        "id": "Search ID", "method": "Search", "sort_order": "Sort", "search_calls": "Search calls",
        "metadata_calls": "Metadata calls", "new_videos": "New unique", "rediscovered": "Rediscovered unique",
        "results": "Occurrences", "channels": "Known channels", "pages": "Pages", "status": "Status",
        "duration_seconds": st.column_config.NumberColumn("Runtime (s)", format="%.2f"), "error": "Error",
        **datetime_columns({"started_at": "Started", "window_after": "Published from", "window_before": "Published through"}, tz),
    }
    selected = select_row(frame, f"runs-{key}-{offset}", columns, config)
    if selected is None:
        st.caption("Select an execution to see its original result order and API requests.")
        return
    run_id = int(selected["id"])
    st.subheader(f"Search {selected['method']} · #{run_id}")
    if selected["error"]:
        st.warning(selected["error"])
    total, _ = data.appearance_rows(db, run_id=run_id, limit=0)
    if total:
        offset = page_number("Result page", total, f"results-{run_id}")
        _, results = data.appearance_rows(db, run_id=run_id, limit=PAGE_SIZE, offset=offset)
        if results:
            appearance_table(results, tz, with_video=True)
    else:
        if selected.get("archived_results") and pd.notna(selected["archived_results"]):
            st.info("Individual results expired under the retention policy. Execution totals remain available.")
        else:
            st.info("No video results were recorded for this execution.")
    with st.expander("API requests and parameters"):
        for request in db.execute("SELECT * FROM api_requests WHERE run_id=? ORDER BY id", (run_id,)):
            st.caption(f"YouTube {request['resource']}.list · {display_time(request['requested_at'], tz)} · "
                       f"HTTP {request['http_status'] or '—'}")
            if request["error"]:
                st.text(request["error"])
            st.json(json.loads(request["parameters"] or "{}"), expanded=False)


def show_analytics(db, now, tz):
    st.title("Discovery Analytics")
    st.caption("These charts describe videos and appearances collected by TrendRadar.")
    days = st.selectbox("Time range", (7, 14, 30, 90), index=2, format_func=lambda value: f"Last {value} days")
    start = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days-1)
    visibility = data.visibility_summary(db, start)
    age = data.age_summary(db, start)
    unique, occurrences = visibility["unique_videos"], visibility["occurrences"]
    repeat = (occurrences - unique) / occurrences if occurrences else None
    across = visibility["across_methods"] / unique if unique else None
    metrics([
        ("Repeat occurrence rate", "—" if repeat is None else f"{repeat:.1%}"),
        ("Videos seen in multiple methods", "—" if across is None else f"{across:.1%}"),
        ("Average age at discovery", "—" if age["average_hours"] is None else f"{age['average_hours']:.1f} h"),
        ("Median age at discovery", "—" if age["median_hours"] is None else f"{age['median_hours']:.1f} h"),
    ])
    st.caption("Repeat occurrences are appearances above the distinct ID count in this period.")
    rows = data.daily_activity(db, start, tz)
    st.subheader("Daily collection activity")
    activity_chart(rows, {"new_videos": "New unique videos", "appearances": "Search appearances"}, "Records")
    st.subheader("Channels in search results")
    activity_chart(rows, {"channels": "Distinct channels"}, "Channels")
    st.subheader("Yield by search method")
    methods = data.method_activity(db, start)
    if methods:
        frame = pd.DataFrame(methods)
        st.bar_chart(frame, x="method", y="new_videos", x_label="Search method", y_label="New unique videos")
        st.dataframe(frame, hide_index=True, column_config={"method": "Search", "new_videos": "New unique",
                     "rediscovered": "Rediscovered unique per run", "requests": "Search calls", "new_per_call": "New per call"})
    else:
        st.info("Method breakdowns will appear after the first automatic or manual search.")
    st.subheader("Pagination yield")
    pages = data.pagination_activity(db, start)
    if pages:
        st.dataframe(pages, hide_index=True, column_config={"method": "Search", "page_number": "Page",
                     "pages": "Pages retrieved", "occurrences": "Returned", "new_in_run": "New to this run",
                     "new_videos": "New to TrendRadar", "avg_new": "Avg. new videos per page"})
    else:
        st.info("There are no recorded search pages in this period.")
    st.subheader("Observed view counts")
    values = data.view_distribution(db, start)
    if values:
        frame = pd.DataFrame(values)
        labels = ["0–999", "1K–9,999", "10K–99,999", "100K–999,999", "1M+"]
        frame["range"] = frame["bucket"].map(dict(enumerate(labels)))
        chart = alt.Chart(frame).mark_bar().encode(x=alt.X("range:O", title="Views", sort=labels),
                                                  y=alt.Y("observations:Q", title="Measurements"),
                                                  tooltip=["range:O", "observations:Q"])
        st.altair_chart(chart, width="stretch")
    else:
        st.info("There are no retained view counts in this period.")


def show_controls(db, now, tz):
    st.title("Collection Controls")
    cfg = settings(db)
    status = live_status(db, now)
    used = requests_used(db, now)
    metrics([("Collector", status), ("Search calls today · Pacific", number(used)),
             ("Estimated calls left", number(max(0, cfg["daily_budget"] - used)))])
    st.caption(f"Local request ledger · Resets {display_time(next_reset(now), tz)} · Google Cloud balance is separate")
    if cfg["blocked_until"] and cfg["blocked_until"] > stamp(now):
        st.warning(f"{cfg['block_reason']} Collection resumes after {display_time(cfg['blocked_until'], tz)}.")
    cloud = is_postgres(db)
    if cloud:
        show_cloud_health(db, now, tz)
    elif status == "Stopped":
        st.info("Start the local worker in a VS Code terminal to process queued searches.")
        st.code(".venv/bin/python discovery.py schedule", language="bash")
    elif cfg["heartbeat_at"]:
        st.caption(f"Last worker check-in · {display_time(cfg['heartbeat_at'], tz)}")
    if st.button("Resume collection" if cfg["paused"] else "Pause collection"):
        with db:
            db.execute("UPDATE collector_settings SET paused=? WHERE id=1", (int(not cfg["paused"]),))
        st.rerun()
    st.caption("Pausing allows an in-progress search to finish. GitHub Actions checks the pause before starting new work." if cloud else
               "Pausing leaves an in-progress search free to finish. Collection requires the local worker and an awake Mac.")
    st.subheader("Scheduled searches")
    show_schedule(db, now, tz)
    st.subheader("Run a search")
    if cloud:
        st.caption("Queued searches run on the next enabled GitHub Actions job when quota permits.")
    active = {row[0] for row in db.execute("SELECT method FROM search_runs WHERE status IN ('queued','running')")}
    for column, (method, spec) in zip(st.columns(3), METHODS.items()):
        if column.button(f"Queue Search {method}", key=f"queue-{method}", disabled=method in active, width="stretch"):
            if queue_manual(db, method, now):
                st.toast(f"Search {method} queued.")
            st.rerun()
        column.caption(f"{spec.name} · {spec.newest_days}–{spec.oldest_days} days")
        if method in active:
            column.caption("Waiting or running")
    st.subheader("Search budget and pagination")
    with st.form("collector-settings"):
        a, b, c, d = st.columns(4)
        budget = a.number_input("Daily search cap", min_value=1, value=cfg["daily_budget"])
        reserve = b.number_input("Reserve from pagination", min_value=0, value=cfg["reserve"])
        pages = c.number_input("Maximum pages per search", min_value=1, max_value=10, value=cfg["max_pages"])
        threshold = d.number_input("Minimum new IDs to page", min_value=1, max_value=50, value=cfg["min_new_ids"])
        if st.form_submit_button("Save settings"):
            if reserve >= budget:
                st.error("Reserved calls must be lower than the daily cap.")
            else:
                with db:
                    db.execute("UPDATE collector_settings SET daily_budget=?, reserve=?, max_pages=?, min_new_ids=? WHERE id=1",
                               (budget, reserve, pages, threshold))
                st.success("Collector settings saved.")
    st.caption("A/B/C use 66 first pages on a normal day. Set the cap to the amount available to TrendRadar in Google Cloud.")
    st.subheader("Recent executions and errors")
    _, runs = data.history_page(db, (), None, 8, 0)
    if runs:
        frame = times(pd.DataFrame(runs), ["started_at"], tz)
        st.dataframe(frame, column_order=["id", "method", "started_at", "status", "search_calls", "error"],
                     hide_index=True, column_config={"id": "Search ID", "method": "Search", "status": "Status",
                     "search_calls": "Search calls", "error": "Error", **datetime_columns({"started_at": "Started"}, tz)})
    errors = [dict(row) for row in db.execute("""
        SELECT resource, requested_at, http_status, error FROM api_requests
        WHERE error IS NOT NULL ORDER BY id DESC LIMIT 8
    """)]
    if errors:
        st.dataframe(times(pd.DataFrame(errors), ["requested_at"], tz), hide_index=True,
                     column_config={"resource": "API", "http_status": "HTTP", "error": "Error",
                                    **datetime_columns({"requested_at": "Request time"}, tz)})
    if not runs and not errors:
        st.info("No collector activity is recorded yet.")


def show_cloud_health(db, now, tz):
    jobs = [dict(row) for row in db.execute("""
        SELECT run_key, attempt, mode, scheduled_at, started_at, finished_at, status, error, database_bytes
        FROM cloud_jobs ORDER BY started_at DESC LIMIT 12
    """)]
    latest_completed = db.execute("SELECT max(finished_at) FROM cloud_jobs WHERE status IN ('success','partial') AND mode!='check'").fetchone()[0]
    latest_scheduled = db.execute("SELECT max(started_at) FROM cloud_jobs WHERE mode='due'").fetchone()[0]
    today = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    counts = db.execute("""
        SELECT count(*) FILTER (WHERE first_discovered_at>=?), count(*) FILTER (WHERE first_discovered_at>=?) FROM videos
    """, (stamp(today), stamp(today.replace(day=1)))).fetchone()
    metrics([("Retained discoveries today", number(counts[0])), ("Retained discoveries this month", number(counts[1]))])
    st.caption(f"Last completed collection · {display_time(latest_completed, tz)}")
    st.caption(f"Latest scheduled job start · {display_time(latest_scheduled, tz)}")
    st.caption(f"Last retention audit · {display_time(settings(db)['last_retention_at'], tz)}")
    oldest = db.execute("SELECT min(scheduled_at) FROM search_runs WHERE method='A'").fetchone()[0]
    if oldest and not settings(db)["paused"]:
        first = max(current_slot(now - timedelta(hours=24), "A"), datetime.fromisoformat(oldest))
        last = current_slot(now - timedelta(minutes=20), "A")
        if first <= last:
            expected = int((last - first).total_seconds() // 1800) + 1
            recorded = db.execute("""
                SELECT count(*) FROM search_runs WHERE method='A' AND scheduled_at BETWEEN ? AND ?
            """, (stamp(first), stamp(last))).fetchone()[0]
            st.caption(f"Unrecorded A slots in the last 24 hours · {max(0, expected-recorded)}")
    if jobs:
        size = jobs[0]["database_bytes"]
        if size is not None:
            st.caption(f"Database at last check · {size / (1024*1024):,.1f} MiB · Collection hold at 400 MiB")
        frame = times(pd.DataFrame(jobs), ["scheduled_at", "started_at", "finished_at"], tz)
        frame["elapsed"] = (frame["finished_at"] - frame["started_at"]).dt.total_seconds().round(1)
        frame["slot_delay"] = (frame["started_at"] - frame["scheduled_at"]).dt.total_seconds().div(60).round(1)
        st.dataframe(frame, column_order=["run_key", "attempt", "mode", "scheduled_at", "started_at", "slot_delay",
                     "elapsed", "status", "error"], hide_index=True, column_config={
            "run_key": "GitHub run", "slot_delay": "Minutes after slot", "elapsed": "Runtime (s)",
            **datetime_columns({"scheduled_at": "Selected UTC slot", "started_at": "Started"}, tz),
        })


def main():
    st.set_page_config(page_title="TrendRadar · YouTube Discovery", page_icon="📡", layout="wide")
    st.markdown("""<style>
        [data-testid="stMetricValue"] {font-size: clamp(1rem, 2vw, 1.85rem);}
        [data-testid="stMetricValue"] > div, [data-testid="stMetricLabel"] {white-space: normal;}
        [data-testid="stMainBlockContainer"] {padding-top: 2.25rem;}
    </style>""", unsafe_allow_html=True)
    st.sidebar.title("TrendRadar")
    page = st.sidebar.radio("Navigate", PAGES, label_visibility="collapsed")
    tz = ZoneInfo(st.sidebar.selectbox("Display time zone", ZONES))
    st.sidebar.button("Refresh dashboard", icon=":material/refresh:", width="stretch")
    now = datetime.now(UTC)
    try:
        with storage.open_database() as db:
            if page == "Overview":
                show_overview(db, now, tz)
            elif page == "Video Explorer":
                show_videos(db, now, tz)
            elif page == "Search History":
                show_history(db, tz)
            elif page == "Discovery Analytics":
                show_analytics(db, now, tz)
            else:
                show_controls(db, now, tz)
    except (OSError, sqlite3.Error, DatabaseUnavailable):
        st.error("TrendRadar could not open its local data. Refresh the dashboard after checking database access.")


if __name__ == "__main__":
    main()
