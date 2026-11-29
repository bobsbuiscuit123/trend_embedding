"""Repeatable local checks. Every YouTube response in this suite is mocked."""
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import requests

import dashboard_data
import discovery
import storage
from discovery_store import (
    BudgetExhausted, CollectorBusy, add_snapshot, collector_lock,
    next_reset, queue_manual, recover_worker, requests_used, reserve_call, settings, stamp, worker_active,
)
from youtube_api import YouTube, YouTubeError

NOW = datetime(2026, 3, 3, 12, 0, tzinfo=UTC)


def results(ids, next_token=None):
    return {
        "items": [{
            "id": {"videoId": video_id},
            "snippet": {"publishedAt": "2026-03-02T18:00:00Z", "channelId": "channel-1"},
        } for video_id in ids],
        "nextPageToken": next_token,
    }


def detail(video_id, views=12000):
    return {
        "id": video_id,
        "snippet": {"title": f"Sample {video_id}", "description": "A video description",
                    "channelTitle": "Creator", "channelId": "channel-1",
                    "publishedAt": "2026-03-02T18:00:00Z", "thumbnails": {}},
        "statistics": {"viewCount": str(views), "commentCount": "4"},
        "contentDetails": {"duration": "PT42S", "caption": "true"},
    }


class Response:
    def __init__(self, body, code=200):
        self.body, self.status_code = body, code

    def json(self):
        return self.body


class Session:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.sent = []

    def get(self, url, *, params, **kwargs):
        self.sent.append((url.rsplit("/", 1)[-1], dict(params)))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "trendradar.sqlite3"
        database = storage.open_database(self.path)
        self.db = database.__enter__()
        self.addCleanup(database.__exit__, None, None, None)
        self.now = NOW
        self.delays = []

    def mock_api(self, *responses):
        session = Session(*responses)
        return YouTube(self.db, session, clock=lambda: self.now, sleep=self.delays.append), session

    def run_method(self, api, method="A", **kwargs):
        self.assertTrue(queue_manual(self.db, method, self.now))
        run = self.db.execute("SELECT * FROM search_runs WHERE status='queued' AND method=?", (method,)).fetchone()
        return discovery.run_search(self.db, api, run, scheduled_worker=False, **kwargs)

    def test_searches_are_keyword_free_with_utc_windows_and_intervals(self):
        input_time = NOW.astimezone(ZoneInfo("Pacific/Auckland"))
        for key, order, start, end, interval in (
            ("A", "date", 1, 0, 30), ("B", "viewCount", 7, 1, 120), ("C", "viewCount", 21, 7, 240),
        ):
            with self.subTest(key=key):
                params = discovery.search_parameters(key, input_time)
                self.assertNotIn("q", params)
                self.assertEqual((params["type"], params["videoDuration"], params["maxResults"]), ("video", "short", 50))
                self.assertEqual(params["order"], order)
                self.assertEqual(datetime.fromisoformat(params["publishedAfter"]), NOW - timedelta(days=start))
                self.assertEqual(params["publishedAfter"][-6:], "+00:00")
                self.assertEqual(datetime.fromisoformat(params["publishedBefore"]), NOW - timedelta(days=end))
                self.assertEqual(discovery.METHODS[key].interval_minutes, interval)

    def test_quota_limit_is_atomic_and_resets_in_pacific_time(self):
        self.db.execute("UPDATE collector_settings SET daily_budget=3,reserve=1")
        self.db.commit()
        first = next_reset(self.now) - timedelta(seconds=1)
        reserve_call(self.db, "search", {}, first)
        reserve_call(self.db, "search", {}, first, protected=1)
        with self.assertRaises(BudgetExhausted):
            reserve_call(self.db, "search", {}, first, protected=1)
        reserve_call(self.db, "search", {}, first)
        with self.assertRaises(BudgetExhausted):
            reserve_call(self.db, "search", {}, first)
        reserve_call(self.db, "videos", {}, first)
        self.assertEqual(requests_used(self.db, first), 3)
        self.assertEqual(requests_used(self.db, next_reset(first)), 0)
        reserve_call(self.db, "search", {}, next_reset(first))

    def test_queued_slots_are_reserved_from_optional_calls(self):
        before = discovery.pending_slots_today(self.db, NOW)
        discovery.enqueue_due(self.db, NOW)
        self.assertEqual(discovery.pending_slots_today(self.db, NOW), before)
        self.assertEqual(self.db.execute("SELECT count(*) FROM search_runs WHERE status='queued'").fetchone()[0], 3)

    def test_pagination_deduplicates_batched_details_but_preserves_rank(self):
        ids = [f"video-{i:02}" for i in range(50)]
        extra = "extra"
        api, session = self.mock_api(
            Response(results(ids, "page-two")), Response(results([ids[1], extra])),
            Response({"items": [detail(i) for i in ids]}), Response({"items": [detail(extra)]}),
        )
        self.assertEqual(self.run_method(api), "success")
        self.assertEqual(len(session.sent), 4)
        self.assertEqual(session.sent[1][1]["pageToken"], "page-two")
        self.assertEqual(len(session.sent[2][1]["id"].split(",")), 50)
        self.assertEqual(session.sent[3][1]["id"], extra)
        self.assertEqual(self.db.execute("SELECT count(*) FROM videos").fetchone()[0], 51)
        self.assertEqual(self.db.execute("SELECT count(*) FROM engagement_snapshots").fetchone()[0], 51)
        _, first = dashboard_data.history_page(self.db, (), None, 25, 0)
        self.assertEqual((first[0]["new_videos"], first[0]["rediscovered"], first[0]["results"]), (51, 0, 52))
        _, ranks = dashboard_data.appearance_rows(self.db, video_id=ids[1])
        self.assertEqual([(r["page_number"], r["rank"], r["is_new"], r["view_count"]) for r in ranks],
                         [(1, 2, 1, 12000), (2, 51, 0, 12000)])
        page = self.db.execute("SELECT new_videos,new_ids_in_run FROM search_pages WHERE page_number=2").fetchone()
        self.assertEqual(tuple(page), (1, 1))

    def test_skips_paging_when_a_first_page_is_small_or_has_low_novelty(self):
        api, session = self.mock_api(Response(results(["one"], "next")), Response({"items": [detail("one")]}))
        self.assertEqual(self.run_method(api), "success")
        self.assertEqual([r for r, _ in session.sent], ["search", "videos"])
        ids = [f"video-{i}" for i in range(50)]
        api, _ = self.mock_api(Response(results(ids)), Response({"items": [detail(i) for i in ids]}))
        self.now += timedelta(minutes=1)
        self.assertEqual(self.run_method(api), "success")
        self.now += timedelta(minutes=1)
        api, session = self.mock_api(Response(results(ids, "low-yield")), Response({"items": [detail(i) for i in ids]}))
        self.assertEqual(self.run_method(api), "success")
        self.assertEqual([r for r, _ in session.sent], ["search", "videos"])

    def test_rediscovery_and_refresh_do_not_rewrite_earlier_counts(self):
        time_a = self.now
        api, _ = self.mock_api(Response(results(["watch"])), Response({"items": [detail("watch", 2000)]}))
        self.assertEqual(self.run_method(api), "success")
        self.now += timedelta(days=4)
        time_b = self.now
        api, _ = self.mock_api(Response(results(["watch"])), Response({"items": [detail("watch", 150000)]}))
        self.assertEqual(self.run_method(api, "B"), "success")
        self.now += timedelta(days=8)
        api, _ = self.mock_api(Response({"items": [detail("watch", 1200000)]}))
        records, key, _ = api.videos(["watch"])
        storage.save_refreshed_batch(self.db, ["watch"], records, stamp(self.now), key)
        with self.db:
            add_snapshot(self.db, key, records[0], "metadata_refresh")
        canonical = self.db.execute("SELECT * FROM videos").fetchone()
        self.assertEqual((canonical["first_discovered_at"], canonical["last_seen_at"], canonical["metadata_updated_at"]),
                         (stamp(time_a), stamp(time_b), stamp(self.now)))
        self.assertEqual(canonical["view_count"], 1200000)
        self.assertEqual(canonical["first_search_method"], "A")
        _, appearances = dashboard_data.appearance_rows(self.db, video_id="watch")
        self.assertEqual([(r["method"], r["view_count"], r["like_count"], r["title"]) for r in appearances],
                         [("A", 2000, None, "Sample watch"), ("B", 150000, None, "Sample watch")])
        actual = [tuple(r) for r in self.db.execute("SELECT source,view_count FROM engagement_snapshots ORDER BY request_id")]
        self.assertEqual(actual, [("initial_discovery", 2000), ("rediscovery", 150000), ("metadata_refresh", 1200000)])

    def test_api_omissions_leave_search_occurrences(self):
        api, _ = self.mock_api(Response(results(["details-omitted"])), Response({"items": []}))
        self.assertEqual(self.run_method(api), "partial")
        count, rows = dashboard_data.appearance_rows(self.db, video_id="details-omitted")
        self.assertEqual(count, 1)
        self.assertIsNone(rows[0]["view_count"])
        self.assertIsNone(rows[0]["measured_at"])
        self.assertEqual(self.db.execute("SELECT availability FROM videos").fetchone()[0], "pending")

    def test_failures_retry_with_backoff_and_daily_quota_stops_immediately(self):
        api, session = self.mock_api(requests.Timeout(), Response({}, 503), Response(results([])))
        self.assertEqual(self.run_method(api), "success")
        self.assertEqual((len(session.sent), self.delays), (3, [1, 3]))
        api, session = self.mock_api(Response({"error": {"errors": [{"reason": "quotaExceeded"}]}}, 403))
        self.assertEqual(self.run_method(api, "B"), "failed")
        self.assertEqual(len(session.sent), 1)
        self.assertEqual(settings(self.db)["blocked_until"], stamp(next_reset(self.now)))
        with self.assertRaises(BudgetExhausted):
            api.get("search", {})

    def test_network_failure_keeps_earlier_page(self):
        ids = [str(i) for i in range(50)]
        api, _ = self.mock_api(Response(results(ids, "later")), Response({}, 400),
                               Response({"items": [detail(i) for i in ids]}))
        self.assertEqual(self.run_method(api), "partial")
        self.assertEqual(dashboard_data.appearance_rows(self.db, run_id=1, limit=0)[0], 50)

    def test_recovery_and_restart_do_not_resend_a_claimed_slot(self):
        discovery.enqueue_due(self.db, NOW)
        self.db.execute("UPDATE search_runs SET status='running' WHERE method='A'")
        self.db.commit()
        request = reserve_call(self.db, "search", {}, NOW, run_id=1)
        with storage.open_database(self.path) as restarted:
            recover_worker(restarted, NOW + timedelta(seconds=10))
            discovery.enqueue_due(restarted, NOW + timedelta(minutes=5))
            self.assertEqual(restarted.execute("SELECT count(*) FROM search_runs").fetchone()[0], 3)
            self.assertEqual(restarted.execute("SELECT status FROM search_runs WHERE method='A'").fetchone()[0], "interrupted")
            self.assertIsNotNone(restarted.execute("SELECT error FROM api_requests WHERE id=?", (request,)).fetchone()[0])
            discovery.enqueue_due(restarted, NOW + timedelta(minutes=30))
            self.assertEqual(restarted.execute("SELECT count(*) FROM search_runs WHERE method='A'").fetchone()[0], 2)

    def test_scheduler_runs_each_due_method_then_waits_for_the_next_slot(self):
        api, session = self.mock_api(*(Response(results([])) for _ in range(4)))
        with collector_lock(self.path):
            for _ in range(3):
                self.assertTrue(discovery.collect_next(self.db, api))
            self.assertFalse(discovery.collect_next(self.db, api))
            self.now += timedelta(minutes=30)
            self.assertTrue(discovery.collect_next(self.db, api))
            self.assertFalse(discovery.collect_next(self.db, api))
        self.assertEqual(len(session.sent), 4)
        methods = [row[0] for row in self.db.execute("SELECT method FROM search_runs ORDER BY id")]
        self.assertEqual(methods, ["A", "B", "C", "A"])

    def test_lock_and_persistent_manual_queue_prevent_overlap(self):
        with collector_lock(self.path):
            self.assertTrue(worker_active(self.path))
            with self.assertRaises(CollectorBusy):
                with collector_lock(self.path):
                    self.fail("second collector acquired the lock")
        self.assertFalse(worker_active(self.path))
        self.assertTrue(queue_manual(self.db, "B", NOW))
        with storage.open_database(self.path) as other:
            self.assertFalse(queue_manual(other, "B", NOW))
            self.assertTrue(queue_manual(other, "C", NOW))

    def test_additive_migration_preserves_legacy_data(self):
        legacy = self.path.with_name("legacy.sqlite3")
        with sqlite3.connect(legacy) as db:
            db.executescript(storage.SCHEMA)
            db.execute("""INSERT INTO videos(video_id,video_url,title,transcript_status,collected_at,
                metadata_updated_at,shorts_status,view_count) VALUES
                ('old','https://www.youtube.com/watch?v=old','Saved','not_requested',?,?,'shorts_candidate',107)""",
                (stamp(NOW), stamp(NOW + timedelta(days=2))))
            db.execute("INSERT INTO discoveries VALUES ('old','Category','Query',?)", (stamp(NOW + timedelta(days=1)),))
        with storage.open_database(legacy) as db:
            self.assertEqual(tuple(db.execute("SELECT title,view_count,first_discovered_at,last_seen_at FROM videos").fetchone()),
                             ("Saved", 107, stamp(NOW), stamp(NOW + timedelta(days=1))))
            self.assertEqual(tuple(db.execute("SELECT * FROM discoveries").fetchone()),
                             ("old", "Category", "Query", stamp(NOW + timedelta(days=1))))
            self.assertEqual(db.execute("SELECT count(*) FROM search_appearances").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM engagement_snapshots").fetchone()[0], 0)
        with storage.open_database(legacy) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)

    def test_old_observations_survive_worker_cycle_and_export(self):
        api, _ = self.mock_api(Response(results(["older-video"])), Response({"items": [detail("older-video")]}))
        self.run_method(api)
        self.now += timedelta(days=60)
        with self.db:
            self.db.execute("UPDATE collector_settings SET paused=1")
        with patch("discovery.time.sleep", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            discovery.serve(self.db, api)

        records = storage.read_videos(self.db)
        self.assertEqual([(row["video_id"], row["view_count"]) for row in records], [("older-video", 12000)])
        self.assertIn(b"older-video", storage.csv_bytes(records))
        record = self.db.execute("SELECT view_count,observed_at FROM engagement_snapshots").fetchone()
        self.assertEqual(tuple(record), (12000, stamp(NOW)))
        _, appearances = dashboard_data.appearance_rows(self.db, video_id="older-video")
        self.assertEqual(len(appearances), 1)
        self.assertEqual(appearances[0]["view_count"], 12000)
        self.assertEqual(dashboard_data.history_page(self.db, (), None, 1, 0)[1][0]["channels"], 1)

    def test_dashboard_sql_filters_and_export(self):
        api, _ = self.mock_api(Response(results(["watch"])), Response({"items": [detail("watch", 6000)]}))
        self.run_method(api)
        filters = {"keyword": "WATCH", "channel": "creator", "methods": ["A"], "appearance": "New",
                   "min_views": 5000, "max_views": 6000, "max_age_hours": 30, "min_age_hours": 1,
                   "shorts": ["shorts_candidate"], "published_after": "2026-03-02T00:00:00Z",
                   "published_before": "2026-03-03T00:00:00Z"}
        total, page = dashboard_data.videos_page(self.db, filters, self.now, "Latest views", 50, 0)
        self.assertEqual(total, 1)
        self.assertEqual((page[0]["methods"], page[0]["appearance_count"]), ("A", 1))
        self.assertIn(b"watch", dashboard_data.export_videos(self.db, filters, self.now, "Latest views"))
        filters["appearance"] = "Rediscovered"
        self.assertEqual(dashboard_data.videos_page(self.db, filters, self.now, "Latest views", 50, 0)[0], 0)
        self.assertEqual(dashboard_data.age_summary(self.db, self.now - timedelta(days=1))["median_hours"], 18)
        self.assertEqual(dashboard_data.daily_activity(self.db, self.now - timedelta(days=1),
                                                       ZoneInfo("America/Chicago"))[0]["appearances"], 1)

    def test_dashboard_navigation_and_control_queue(self):
        from streamlit.testing.v1 import AppTest

        # Use recent observations so the dashboard retention check keeps them.
        self.now = datetime.now(UTC)
        api, _ = self.mock_api(Response(results(["watch"])), Response({"items": [detail("watch")]}))
        self.run_method(api)
        with patch.object(storage, "DATABASE_PATH", self.path):
            app = AppTest.from_file(storage.ROOT / "app.py").run()
            self.assertFalse(app.exception or app.error)
            for page in ("Video Explorer", "Search History", "Discovery Analytics", "Collection Controls"):
                app.sidebar.radio[0].set_value(page).run()
                self.assertFalse(app.exception or app.error, ([str(e) for e in app.exception], [str(e) for e in app.error]))
                self.assertEqual(app.title[0].value, page)
                if page in ("Video Explorer", "Search History"):
                    app.session_state[app.dataframe[0].key] = {"selection": {"rows": [0], "columns": [], "cells": []}}
                    app.run()
                    self.assertFalse(app.exception or app.error)
                    expected = "Sample watch" if page == "Video Explorer" else "Search A · #1"
                    self.assertIn(expected, [item.value for item in app.subheader])
            app.button(key="queue-B").click().run()
            self.assertFalse(app.exception or app.error)
            self.assertTrue(app.button(key="queue-B").disabled)
            self.assertEqual(self.db.execute("SELECT count(*) FROM search_runs WHERE method='B' AND status='queued'").fetchone()[0], 1)
            next(button for button in app.button if button.label == "Pause collection").click().run()
            self.assertEqual(settings(self.db)["paused"], 1)
            next(button for button in app.button if button.label == "Resume collection").click().run()
            self.assertEqual(settings(self.db)["paused"], 0)

    def test_video_detail_renders_observed_history(self):
        from streamlit.testing.v1 import AppTest

        api, _ = self.mock_api(Response(results(["watch"])), Response({"items": [detail("watch")]}))
        self.run_method(api)
        script = """
from zoneinfo import ZoneInfo
from app import show_video_detail
from storage import open_database
with open_database() as db:
    show_video_detail(db, dict(db.execute("SELECT * FROM videos").fetchone()), ZoneInfo("UTC"))
"""
        with patch.object(storage, "DATABASE_PATH", self.path):
            app = AppTest.from_string(script).run()
        self.assertFalse(app.exception or app.error)
        self.assertEqual([tab.label for tab in app.tabs], ["Discovery timeline", "Engagement history", "Video information"])
        self.assertEqual(len(app.get("vega_lite_chart")), 3)


if __name__ == "__main__":
    unittest.main()
