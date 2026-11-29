"""Read YouTube metadata and account for each HTTP attempt locally."""
import os
import re
import time
from datetime import UTC, datetime, timedelta

import isodate
import requests
from dotenv import load_dotenv

from discovery_store import finish_call, next_reset, reserve_call, stamp

API_BASE = "https://www.googleapis.com/youtube/v3"
DETAILS_BATCH_SIZE = 50
DETAILS_FIELDS = (
    "items(id,snippet(title,description,channelId,channelTitle,publishedAt,thumbnails),"
    "contentDetails(duration,caption),statistics(viewCount,likeCount,commentCount))"
)


class YouTubeError(Exception):
    """A sanitized API failure that is safe to log."""


def api_session(root):
    load_dotenv(root / ".env")
    key = os.getenv("YOUTUBE_API_KEY", "").strip()
    if not key:
        raise YouTubeError("YOUTUBE_API_KEY is missing from the local configuration.")
    session = requests.Session()
    session.headers["X-Goog-Api-Key"] = key
    return session


def number_or_none(value):
    # Counts arrive as text. An omitted count stays blank in the database.
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def seconds_or_none(value):
    # Turn a duration such as "PT1M45S" into 105 seconds for sorting.
    # A missing, unreadable, or zero-length duration is treated as unknown.
    if not value:
        return None
    try:
        duration = isodate.parse_duration(value)
    except (ValueError, OverflowError):
        return None
    if isinstance(duration, timedelta) and duration.total_seconds() > 0:
        return int(duration.total_seconds())
    return None


def video_record(item, collected_at):
    # YouTube splits each video's details into groups. Use empty dictionaries
    # for missing groups so their individual fields can be left blank.
    snippet = item.get("snippet") or {}
    content = item.get("contentDetails") or {}
    metrics = item.get("statistics") or {}
    thumbs = snippet.get("thumbnails") or {}
    # YouTube documents this thumbnail version specifically for Shorts.
    # Its presence confirms the format even though the API has no Shorts filter.
    shorts_thumbnail = (thumbs.get("shortsAspectRatio") or {}).get("url")
    # Store one thumbnail URL and prefer the portrait image for a Short.
    thumbnail_url = next(
        (thumbs[size]["url"]
         for size in ("high", "medium", "standard", "maxres", "default")
         if thumbs.get(size, {}).get("url")),
        None,
    )
    # Duration can flag a possible Short. Confirming the format requires more
    # information than the duration alone provides.
    duration_seconds = seconds_or_none(content.get("duration"))
    if shorts_thumbnail:
        shorts_status = "confirmed_short"
    elif duration_seconds is None:
        shorts_status = "unknown"
    elif duration_seconds <= 180:
        shorts_status = "shorts_candidate"
    else:
        shorts_status = "regular"
    # Caption availability is a flag from YouTube. Text downloads require
    # permission to edit the video, so this key-based collector saves the flag
    # and explains why the transcript field is empty.
    caption_flag = content.get("caption")
    has_captions = {"true": True, "false": False}.get(caption_flag)
    transcript_status = {True: "not_authorized", False: "unavailable", None: "not_requested"}
    # Flatten the API response into the fields used by SQLite and the CSV.
    video_id = item["id"]
    video_url = (
        f"https://www.youtube.com/shorts/{video_id}"
        if shorts_thumbnail else f"https://www.youtube.com/watch?v={video_id}"
    )
    return {
        "video_id": video_id,
        "video_url": video_url,
        "title": snippet.get("title"),
        "description": snippet.get("description"),
        "transcript": None,
        "transcript_status": transcript_status[has_captions],
        "has_captions": int(has_captions) if has_captions is not None else None,
        "thumbnail_url": shorts_thumbnail or thumbnail_url,
        "channel_name": snippet.get("channelTitle"),
        "channel_id": snippet.get("channelId"),
        "published_at": snippet.get("publishedAt"),
        "collected_at": collected_at,
        "metadata_updated_at": collected_at,
        "view_count": number_or_none(metrics.get("viewCount")),
        "like_count": number_or_none(metrics.get("likeCount")),
        "comment_count": number_or_none(metrics.get("commentCount")),
        "duration_iso8601": content.get("duration"),
        "duration_seconds": duration_seconds,
        "shorts_status": shorts_status,
    }


class YouTube:
    """Share one connection across search pages and batches of video details."""

    def __init__(self, db, session, clock=None, sleep=time.sleep):
        self.db = db
        self.session = session
        self.now = clock or (lambda: datetime.now(UTC))
        self.sleep = sleep

    def get(self, resource, params, *, run_id=None, protected=0):
        # The count includes failed and retried calls. Reserve before sending
        # because a timeout still may have reached YouTube.
        for attempt in range(3):
            allowance = protected() if callable(protected) else protected
            request_id = reserve_call(self.db, resource, params, self.now(), run_id, allowance)
            status = None
            reasons = set()
            try:
                response = self.session.get(
                    f"{API_BASE}/{resource}", params=params, timeout=(5, 20), allow_redirects=False,
                )
                status = response.status_code
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
                if status == 200 and isinstance(payload, dict) and isinstance(payload.get("items"), list):
                    finished = self.now()
                    finish_call(self.db, request_id, finished, status)
                    return payload, request_id, finished
                error = payload.get("error") if isinstance(payload, dict) else None
                if isinstance(error, dict):
                    reasons = {
                        value for value in [
                            error.get("status"),
                            *(detail.get("reason") for detail in (error.get("errors") or []) + (error.get("details") or [])
                              if isinstance(detail, dict)),
                        ]
                        if isinstance(value, str) and re.fullmatch(r"[A-Za-z_]+", value)
                    }
            except requests.RequestException:
                pass
            finished = self.now()
            codes = {reason.casefold().replace("_", "") for reason in reasons}
            block = None
            if codes & {"quotaexceeded", "dailylimitexceeded", "dailylimitexceededunreg"}:
                block = next_reset(finished)
            elif status == 429 or codes & {"ratelimitexceeded", "userratelimitexceeded", "resourceexhausted"}:
                block = finished + timedelta(minutes=15)
            reason_text = ", ".join(sorted(reasons))
            error = f"YouTube {resource}.list " + (f"HTTP {status}" if status else "network error")
            if reason_text:
                error += f" ({reason_text})"
            finish_call(self.db, request_id, finished, status, error, block)
            retryable = status is None or status == 408 or status >= 500 or status == 200
            if block or not retryable or attempt == 2:
                raise YouTubeError(error)
            self.sleep((1, 3)[attempt])

    def videos(self, ids, *, run_id=None):
        payload, request_id, observed_at = self.get("videos", {
            "part": "snippet,contentDetails,statistics", "id": ",".join(ids), "fields": DETAILS_FIELDS,
        }, run_id=run_id)
        by_id = {
            item["id"]: video_record(item, stamp(observed_at)) for item in payload["items"] if item.get("id")
        }
        return [by_id[video_id] for video_id in ids if video_id in by_id], request_id, observed_at
