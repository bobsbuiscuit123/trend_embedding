# This is the terminal entry point. It searches YouTube for video IDs, looks up
# their metadata, and hands each batch to storage.py. It also refreshes saved
# videos and exports the full database as a CSV.
import argparse
import sqlite3
import sys
from collections import deque
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from discovery_store import BudgetExhausted, CollectorBusy, collector_lock, expire_observations, settings
from youtube_api import DETAILS_BATCH_SIZE, YouTube, YouTubeError, api_session
from postgres import DatabaseUnavailable, dashboard_url
import storage
from storage import (
    EXPORT_PATH,
    ROOT,
    csv_bytes,
    open_database,
    read_videos,
    save_refreshed_batch,
    save_search_page,
    utc_timestamp,
    video_ids,
)

@dataclass(frozen=True)
class Topic:
    # The category is our label. The query is the text we send to YouTube.
    category: str
    query: str


# Put a mix of categories near the front so a small run can cover several
# interests. The two unrelated searches broaden the sample.
TOPICS = (
    Topic("Sensory toys", "NeeDoh squishy sensory toy"),
    Topic("Collectibles", "Labubu Pop Mart unboxing"),
    Topic("Drinkware", "Stanley Quencher tumbler review"),
    Topic("Drinkware", "Owala FreeSip water bottle"),
    Topic("Skincare", "viral skincare products sunscreen review"),
    Topic("Gadgets", "viral kitchen gadgets test"),
    Topic("Other consumer trends", "viral hair accessories review"),
    Topic("Unrelated", "beginner balcony gardening tips"),
    Topic("Sensory toys", "Squishmallows vs NeeDoh squishies"),
    Topic("Collectibles", "Sonny Angel Smiski blind box unboxing"),
    Topic("Drinkware", "Hydro Flask vs Yeti water bottle"),
    Topic("Skincare", "CeraVe vs Byoma skincare routine"),
    Topic("Gadgets", "viral portable tech gadgets review"),
    Topic("Other consumer trends", "viral running shoes review"),
    Topic("Unrelated", "road trip scenery travel vlog"),
    Topic("Collectibles", "Pop Mart Skullpanda blind box"),
    Topic("Sensory toys", "NeeDoh Nice Cube vs Crazy Aaron Thinking Putty"),
    Topic("Drinkware", "Stanley vs Owala tumbler comparison"),
    Topic("Skincare", "The Ordinary Glow Recipe skincare comparison"),
    Topic("Gadgets", "viral desk accessories and gadgets"),
)


def collect(db, api, args):
    # Count confirmed Shorts and candidates toward the same target. Start
    # with the first page of each search and work through them in order.
    total = len(video_ids(db))
    queue = deque((topic, None) for topic in TOPICS)
    search_calls = 0
    detail_calls = 0
    # Stop when we run out of pages, reach the target, or hit the search cap.
    while queue and total < args.target and search_calls < args.max_search_requests:
        topic, page_token = queue.popleft()
        # A search returns video IDs and a token for the next page. YouTube's
        # "short" search filter means under four minutes.
        params = {
            "part": "snippet",
            "type": "video",
            "q": f"{topic.query} #shorts",
            "maxResults": args.page_size,
            "videoDuration": "short",
            "fields": "nextPageToken,items(id(videoId))",
        }
        # Date filters apply to publication time. A page token resumes one search.
        if args.published_after:
            params["publishedAfter"] = args.published_after
        if args.published_before:
            params["publishedBefore"] = args.published_before
        if page_token:
            params["pageToken"] = page_token
        search_calls += 1
        result, _, _ = api.get("search", params, protected=settings(db)["reserve"])
        # A dictionary keeps the first position of each ID within this page.
        ids = list(dict.fromkeys(
            item["id"]["videoId"] for item in result["items"] if item.get("id", {}).get("videoId")
        ))
        # Save after each metadata request so later errors leave a usable sample.
        if ids:
            detail_calls += 1
            videos, request_id, _ = api.videos(ids)
            added, total = save_search_page(db, videos, topic.category, params["q"], args.target, request_id)
            print(f"{topic.query}: added {added}, {total} saved", flush=True)
        # Put the next page at the back so the other searches get a turn.
        next_page = result.get("nextPageToken")
        if next_page and next_page != page_token:
            queue.append((topic, next_page))

    print(f"{total} Shorts and candidates ({search_calls} search calls, {detail_calls} metadata calls).")
    if total < args.target:
        print(f"Stopped below the target of {args.target}. Saved records are available in the explorer.")


def refresh(db, api):
    # Recheck saved videos by ID. Each response supplies a duration and may
    # also include the thumbnail that confirms a Short.
    ids = [row[0] for row in db.execute("SELECT video_id FROM videos ORDER BY video_id")]
    updated = unavailable = calls = 0
    for start in range(0, len(ids), DETAILS_BATCH_SIZE):
        batch = ids[start:start + DETAILS_BATCH_SIZE]
        # Save when the request started so SQLite can compare it with other writes.
        requested_at = utc_timestamp()
        videos, request_id, _ = api.videos(batch)
        unavailable += save_refreshed_batch(db, batch, videos, requested_at, request_id)
        updated += len(videos)
        calls += 1
    total = len(video_ids(db))
    print(f"Checked {updated} video records in {calls} requests. Marked {unavailable} unavailable videos.")
    print(f"{total} Shorts and candidates saved.")


def positive_int(text):
    # argparse uses this to reject invalid targets and request caps.
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("Use a positive integer.") from None
    if value < 1:
        raise argparse.ArgumentTypeError("Use a positive integer.")
    return value


def utc_midnight(text):
    # Convert a calendar date from the terminal to a UTC timestamp for YouTube.
    try:
        return datetime.combine(date.fromisoformat(text), datetime.min.time(), UTC).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError("Use a date such as 2024-01-01.") from None


def main():
    # Define the collect, refresh, and export commands and read the user's options.
    parser = argparse.ArgumentParser(description="Collect and export YouTube Shorts and Shorts candidates for TrendRadar.")
    commands = parser.add_subparsers(dest="command", required=True)
    collection = commands.add_parser("collect", help="Run the legacy keyword search manually.")
    collection.add_argument("--target", type=positive_int, default=400, help="Target number of Shorts and candidates (default: 400).")
    collection.add_argument(
        "--max-search-requests", type=positive_int, default=24, help="Per-run search call cap (default: 24).",
    )
    collection.add_argument(
        "--page-size", type=int, choices=range(1, 51), default=50, metavar="1–50",
        help="Search results per page (default: 50).",
    )
    collection.add_argument("--published-after", type=utc_midnight, metavar="YYYY-MM-DD")
    collection.add_argument("--published-before", type=utc_midnight, metavar="YYYY-MM-DD")
    commands.add_parser("refresh", help="Refresh saved metadata and record a new engagement observation.")
    export = commands.add_parser("export", help="Export Shorts and candidates as UTF-8 CSV.")
    export.add_argument("--output", type=Path, default=EXPORT_PATH)
    args = parser.parse_args()

    # Export reads from the local database, so it can finish before API setup.
    if args.command == "export":
        if args.output.suffix.lower() != ".csv":
            parser.error("The output must use a .csv extension.")
        with open_database() as db:
            records = read_videos(db)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(csv_bytes(records))
        print(f"Exported {len(records)} videos to {args.output}.")
        return

    if args.command == "collect" and args.published_after and args.published_before:
        if args.published_after >= args.published_before:
            parser.error("--published-after must be earlier than --published-before.")

    if dashboard_url(ROOT):
        raise CollectorBusy("This dashboard uses PostgreSQL. Run production searches through GitHub Actions.")
    with collector_lock(storage.DATABASE_PATH), api_session(ROOT) as session, open_database(storage.DATABASE_PATH) as db:
        expire_observations(db)
        api = YouTube(db, session)
        if args.command == "collect":
            collect(db, api, args)
        else:
            refresh(db, api)


# Run the terminal command when this file is executed directly.
if __name__ == "__main__":
    try:
        main()
    except (YouTubeError, BudgetExhausted, CollectorBusy, DatabaseUnavailable, OSError, sqlite3.Error) as error:
        print(f"TrendRadar: {error}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        # Ctrl+C stops the run. Each completed page has already been saved.
        print("\nStopped. Completed batches are saved.", file=sys.stderr)
        sys.exit(130)
