-- Run as the Supabase SQL Editor administrator to create or upgrade TrendRadar.
-- Reapplying this file preserves existing observations.
BEGIN;
-- Serialize the upgrade with the collector and the legacy cleanup.
SELECT pg_advisory_xact_lock(817063201);
DO $migration$
BEGIN
    IF to_regclass('trendradar.schema_migrations') IS NOT NULL THEN
        IF EXISTS (SELECT 1 FROM trendradar.schema_migrations WHERE version IN (1, 2)) THEN
            RETURN;
        END IF;
        RAISE EXCEPTION 'An unrecognized TrendRadar migration is present';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname='trendradar') THEN
        RAISE EXCEPTION 'TrendRadar schema exists without its migration marker';
    END IF;
    CREATE SCHEMA trendradar;
    SET LOCAL search_path TO trendradar, pg_catalog;
    CREATE TABLE videos (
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
        published_at timestamptz,
        collected_at timestamptz NOT NULL,
        metadata_updated_at timestamptz,
        first_discovered_at timestamptz,
        last_seen_at timestamptz,
        first_search_method text,
        availability text NOT NULL DEFAULT 'available',
        view_count bigint,
        like_count bigint,
        comment_count bigint,
        duration_iso8601 TEXT,
        duration_seconds INTEGER,
        shorts_status TEXT NOT NULL CHECK (
            shorts_status IN ('confirmed_short', 'shorts_candidate', 'regular', 'unknown')
        )
    );

    CREATE TABLE discoveries (
        video_id TEXT NOT NULL REFERENCES videos(video_id) ON DELETE CASCADE,
        category TEXT NOT NULL,
        search_query TEXT NOT NULL,
        discovered_at timestamptz NOT NULL,
        PRIMARY KEY (video_id, category, search_query)
    );

    CREATE TABLE search_runs (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        method TEXT NOT NULL CHECK (method IN ('A', 'B', 'C')),
        scheduled_at timestamptz,
        queued_at timestamptz NOT NULL,
        started_at timestamptz,
        finished_at timestamptz,
        window_after timestamptz,
        window_before timestamptz,
        sort_order TEXT,
        parameters TEXT,
        status TEXT NOT NULL CHECK (status IN ('queued','running','success','partial','failed','skipped','interrupted')),
        error TEXT,
        duration_seconds double precision,
        unique_channels integer,
        archived_results integer,
        archived_new integer,
        archived_rediscovered integer,
        UNIQUE (method, scheduled_at)
    );
    CREATE UNIQUE INDEX one_active_method ON search_runs(method) WHERE status IN ('queued', 'running');
    CREATE INDEX recent_runs ON search_runs(started_at DESC);
    CREATE TABLE api_requests (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        run_id bigint REFERENCES search_runs(id),
        resource TEXT NOT NULL CHECK (resource IN ('search', 'videos')),
        quota_day date NOT NULL,
        requested_at timestamptz NOT NULL,
        finished_at timestamptz,
        parameters TEXT,
        http_status INTEGER,
        error TEXT
    );
    CREATE INDEX requests_by_quota_day ON api_requests(quota_day, resource);
    CREATE INDEX requests_by_run ON api_requests(run_id, resource);
    CREATE TABLE search_pages (
        run_id bigint NOT NULL REFERENCES search_runs(id),
        page_number INTEGER NOT NULL CHECK (page_number > 0),
        request_id bigint NOT NULL UNIQUE REFERENCES api_requests(id),
        observed_at timestamptz NOT NULL,
        results_returned INTEGER NOT NULL,
        new_videos INTEGER NOT NULL,
        new_ids_in_run INTEGER NOT NULL,
        has_next_page INTEGER NOT NULL CHECK (has_next_page IN (0, 1)),
        reported_total INTEGER,
        PRIMARY KEY (run_id, page_number)
    );
    CREATE TABLE search_appearances (
        run_id bigint NOT NULL,
        page_number INTEGER NOT NULL,
        rank INTEGER NOT NULL CHECK (rank > 0),
        video_id TEXT NOT NULL REFERENCES videos(video_id),
        observed_at timestamptz NOT NULL,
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
        request_id bigint NOT NULL REFERENCES api_requests(id),
        video_id TEXT NOT NULL REFERENCES videos(video_id),
        observed_at timestamptz NOT NULL,
        source TEXT NOT NULL CHECK (source IN ('initial_discovery','rediscovery','metadata_refresh')),
        view_count bigint,
        like_count bigint,
        comment_count bigint,
        expired_at timestamptz,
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
        heartbeat_at timestamptz,
        blocked_until timestamptz,
        block_reason TEXT
    );
    INSERT INTO collector_settings(id) VALUES (1);
    CREATE INDEX videos_by_first_discovery ON videos(first_discovered_at);
    CREATE INDEX videos_by_publication ON videos(published_at);
    CREATE INDEX videos_by_metadata_age ON videos(metadata_updated_at);
    UPDATE collector_settings SET paused=1;
    CREATE TABLE cloud_jobs (
        run_key text NOT NULL,
        attempt integer NOT NULL,
        mode text NOT NULL CHECK (mode IN ('check','smoke','due')),
        scheduled_at timestamptz,
        started_at timestamptz NOT NULL,
        finished_at timestamptz,
        status text NOT NULL CHECK (status IN ('running','success','failed','partial','interrupted','paused','storage_hold')),
        error text,
        database_bytes bigint,
        PRIMARY KEY (run_key,attempt)
    );
    CREATE INDEX cloud_jobs_by_start ON cloud_jobs(started_at DESC);
    CREATE TABLE schema_migrations (version integer PRIMARY KEY);
    REVOKE ALL ON SCHEMA trendradar FROM PUBLIC;
    REVOKE ALL ON ALL TABLES IN SCHEMA trendradar FROM PUBLIC;
END
$migration$;

CREATE OR REPLACE FUNCTION trendradar.queue_search(search_method text)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER
SET search_path TO pg_catalog, trendradar
AS $queue$
BEGIN
    IF search_method NOT IN ('A','B','C') THEN
        RAISE EXCEPTION 'Unknown search method';
    END IF;
    INSERT INTO trendradar.search_runs(method, queued_at, status)
    VALUES (search_method, now(), 'queued') ON CONFLICT DO NOTHING;
    RETURN FOUND;
END
$queue$;
REVOKE ALL ON FUNCTION trendradar.queue_search(text) FROM PUBLIC;

-- Remove only the old TrendRadar cleanup job from this database.
DO $remove_cleanup$
DECLARE
    legacy_job bigint;
BEGIN
    IF to_regclass('cron.job') IS NOT NULL THEN
        FOR legacy_job IN EXECUTE
            'SELECT jobid FROM cron.job WHERE jobname=$1 AND database=current_database()'
            USING 'trendradar-retention'
        LOOP
            PERFORM cron.unschedule(legacy_job);
        END LOOP;
    END IF;
END
$remove_cleanup$;

DROP FUNCTION IF EXISTS trendradar.retention_scheduled();
DROP FUNCTION IF EXISTS trendradar.apply_retention();
INSERT INTO trendradar.schema_migrations VALUES (2) ON CONFLICT DO NOTHING;
COMMIT;
