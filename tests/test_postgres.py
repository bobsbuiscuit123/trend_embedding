"""Integration check for the cloud path against a disposable local PostgreSQL DB."""
import os
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

import dashboard_data
import storage
from cloud_collect import run_job
from discovery_store import queue_manual, requests_used, stamp
from postgres import cloud_lock, open_postgres
from test_discovery import Response, Session, detail, results
from youtube_api import YouTube

TEST_DSN = os.environ.get("TREND_TEST_POSTGRES_DSN")


@unittest.skipUnless(TEST_DSN, "Set TREND_TEST_POSTGRES_DSN to a fresh disposable PostgreSQL test database.")
class PostgresIntegrationTests(unittest.TestCase):
    def test_cloud_workflow_database_and_dashboard(self):
        from streamlit.testing.v1 import AppTest

        config = conninfo_to_dict(TEST_DSN)
        self.assertIn(config.get("host"), ("localhost", "127.0.0.1", "::1"))
        self.assertTrue(config.get("dbname", "").startswith("trendradar_test_"))
        for script in ("schema.sql", "roles.sql", "schema.sql", "roles.sql"):
            with psycopg.connect(TEST_DSN, autocommit=True) as db:
                db.execute((storage.ROOT / "supabase" / script).read_text(), prepare=False)

        worker_dsn = make_conninfo(TEST_DSN, user="trendradar_collector")
        dashboard_dsn = make_conninfo(TEST_DSN, user="trendradar_dashboard")
        now = datetime.now(UTC)
        clock = lambda: now
        with open_postgres(worker_dsn, local_test=True) as worker, open_postgres(dashboard_dsn, local_test=True) as viewer:
            for table in ("videos", "search_runs", "search_appearances", "engagement_snapshots", "discoveries"):
                self.assertEqual(worker.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
            self.assertIsNone(worker.execute("SELECT to_regclass('cron.job')").fetchone()[0])
            self.assertTrue(run_job(worker, None, "check", "A", "check-ready", 1, clock))
            with cloud_lock(worker) as acquired, open_postgres(worker_dsn, local_test=True) as competitor:
                self.assertTrue(acquired)
                with cloud_lock(competitor) as blocked:
                    self.assertFalse(blocked)

            self.assertTrue(queue_manual(viewer, "A"))
            self.assertFalse(queue_manual(viewer, "A"))
            self.assertRaises(psycopg.errors.InsufficientPrivilege, viewer.execute, "DELETE FROM videos")
            first = Session(Response(results(["sample"])), Response({"items": [detail("sample", 2000)]}))
            api = YouTube(worker, first, clock)
            self.assertTrue(run_job(worker, api, "smoke", "A", "smoke", 1, clock))
            self.assertTrue(run_job(worker, api, "smoke", "A", "smoke", 2, clock))
            self.assertEqual([resource for resource, _ in first.sent], ["search", "videos"])

            now += timedelta(minutes=1)
            viewer.execute("UPDATE collector_settings SET paused=0")
            due = Session(
                Response(results(["sample"])), Response({"items": [detail("sample", 4000)]}),
                Response(results(["sample"])), Response({"items": [detail("sample", 5000)]}),
                Response(results(["sample"])), Response({"items": [detail("sample", 6000)]}),
            )
            self.assertTrue(run_job(worker, YouTube(worker, due, clock), "due", "A", "due", 1, clock))
            self.assertEqual(len(due.sent), 6)
            self.assertTrue(run_job(worker, YouTube(worker, due, clock), "due", "A", "due-duplicate", 1, clock))
            self.assertEqual(len(due.sent), 6)
            self.assertEqual(requests_used(worker, now), 4)
            self.assertEqual(len(dashboard_data.appearance_rows(viewer, video_id="sample")[1]), 4)
            self.assertEqual(viewer.execute("SELECT count(*) FROM engagement_snapshots").fetchone()[0], 4)
            self.assertEqual(viewer.execute("SELECT count(*) FROM videos").fetchone()[0], 1)
            self.assertEqual(dashboard_data.daily_activity(viewer, now - timedelta(days=2), ZoneInfo("UTC"))[0]["appearances"], 4)
            self.assertEqual(len(dashboard_data.method_activity(viewer, now - timedelta(days=2))), 3)
            self.assertIn(b"sample", dashboard_data.export_videos(viewer, {"keyword": "SAM"}, now, "Publication date"))

        with patch.object(storage, "open_database", lambda: open_postgres(dashboard_dsn, local_test=True)):
            app = AppTest.from_file(storage.ROOT / "app.py").run()
            self.assertFalse(app.error or app.exception)
            for page in ("Video Explorer", "Search History", "Discovery Analytics", "Collection Controls"):
                app.sidebar.radio[0].set_value(page).run()
                self.assertFalse(app.error or app.exception, [item.value for item in app.error])
                if page in ("Video Explorer", "Search History"):
                    app.session_state[app.dataframe[0].key] = {"selection": {"rows": [0], "columns": [], "cells": []}}
                    app.run()
                    self.assertFalse(app.error or app.exception, [item.value for item in app.error])

        with open_postgres(worker_dsn, local_test=True) as worker:
            old = stamp(datetime.now(UTC) - timedelta(days=31))
            worker.execute("UPDATE videos SET metadata_updated_at=?, first_discovered_at=?, last_seen_at=?", (old, old, old))
            worker.execute("UPDATE engagement_snapshots SET observed_at=?", (old,))
            worker.execute("UPDATE search_appearances SET observed_at=?", (old,))
            worker.execute("UPDATE api_requests SET requested_at=?", (old,))

        with psycopg.connect(TEST_DSN, autocommit=True) as admin:
            # Stock PostgreSQL has no pg_cron. Model its job catalog and
            # unschedule API to exercise an upgrade from the earlier schema.
            admin.execute("""
                UPDATE trendradar.schema_migrations SET version=1;
                CREATE FUNCTION trendradar.retention_scheduled() RETURNS boolean LANGUAGE sql AS $$SELECT true$$;
                CREATE FUNCTION trendradar.apply_retention() RETURNS boolean LANGUAGE sql AS $$SELECT true$$;
                CREATE SCHEMA cron;
                CREATE TABLE cron.job (jobid bigint PRIMARY KEY, jobname text, database name);
                INSERT INTO cron.job VALUES (1,'trendradar-retention',current_database()),
                    (2,'other-job',current_database()), (3,'trendradar-retention','other_database');
                CREATE FUNCTION cron.unschedule(bigint) RETURNS boolean LANGUAGE sql AS $$
                    WITH removed AS (DELETE FROM cron.job WHERE jobid=$1 RETURNING jobid)
                    SELECT EXISTS (SELECT 1 FROM removed)
                $$;
            """, prepare=False)
            schema = (storage.ROOT / "supabase" / "schema.sql").read_text()
            admin.execute(schema, prepare=False)
            admin.execute(schema, prepare=False)
            self.assertEqual(admin.execute("SELECT jobid FROM cron.job ORDER BY jobid").fetchall(), [(2,), (3,)])
            for function in ("trendradar.retention_scheduled()", "trendradar.apply_retention()"):
                self.assertIsNone(admin.execute("SELECT to_regprocedure(%s)", (function,)).fetchone()[0])

        with open_postgres(worker_dsn, local_test=True) as worker:
            self.assertTrue(run_job(worker, None, "check", "A", "check-old-data", 1, clock))
            self.assertEqual(worker.execute("SELECT count(*) FROM videos").fetchone()[0], 1)
            self.assertEqual(worker.execute("SELECT count(*) FROM search_appearances").fetchone()[0], 4)
            counts = worker.execute("SELECT view_count FROM engagement_snapshots ORDER BY request_id")
            self.assertEqual([row[0] for row in counts], [2000, 4000, 5000, 6000])
            self.assertEqual(worker.execute("SELECT count(*) FROM api_requests WHERE parameters::jsonb ? 'id'").fetchone()[0], 4)
            count, history = dashboard_data.history_page(worker, (), None, 50, 0)
            self.assertEqual(count, 4)
            self.assertTrue(all(run["results"] == 1 for run in history))
