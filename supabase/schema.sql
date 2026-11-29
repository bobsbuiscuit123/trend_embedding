-- Bootstrap a dedicated, empty TrendRadar schema as the Supabase SQL Editor administrator.
-- The migration creates private schema objects only. Reapplying a committed migration is a no-op.
BEGIN;
DO $migration$
BEGIN
    IF to_regclass('trendradar.schema_migrations') IS NOT NULL THEN
        IF EXISTS (SELECT 1 FROM trendradar.schema_migrations WHERE version=1) THEN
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
        sanitized_at timestamptz,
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
        block_reason TEXT,
        last_retention_at timestamptz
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
    CREATE TABLE retention_audit (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        applied_at timestamptz NOT NULL,
        cutoff_at timestamptz NOT NULL,
        snapshots_removed integer NOT NULL,
        appearances_removed integer NOT NULL,
        videos_removed integer NOT NULL,
        videos_redacted integer NOT NULL,
        requests_redacted integer NOT NULL
    );
    CREATE TABLE schema_migrations (version integer PRIMARY KEY);
    INSERT INTO schema_migrations VALUES (1);
    REVOKE ALL ON SCHEMA trendradar FROM PUBLIC;
    REVOKE ALL ON ALL TABLES IN SCHEMA trendradar FROM PUBLIC;
END
$migration$;
COMMIT;

BEGIN;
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

-- This is the only cloud operation that removes source data. It uses the
-- database clock, a fixed 29-day cutoff, and the same lock as the worker.
CREATE OR REPLACE FUNCTION trendradar.apply_retention()
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER
SET search_path TO pg_catalog, trendradar
AS $retention$
DECLARE
    retention_time timestamptz := clock_timestamp();
    cutoff timestamptz := retention_time - interval '29 days';
    snapshots integer;
    appearances integer;
    videos integer;
    redacted integer;
    requests integer;
BEGIN
    IF NOT pg_try_advisory_xact_lock(817063201) THEN
        RETURN false;
    END IF;

    -- Archive local collection totals before removing the individual YouTube
    -- result positions. Older runs keep their outcome and request accounting.
    UPDATE trendradar.search_runs r SET
        archived_results=(SELECT coalesce(sum(p.results_returned),0) FROM trendradar.search_pages p WHERE p.run_id=r.id),
        archived_new=(SELECT count(*) FROM trendradar.search_appearances a WHERE a.run_id=r.id AND a.is_new=1),
        archived_rediscovered=(
            SELECT count(DISTINCT a.video_id) - count(*) FILTER (WHERE a.is_new=1)
            FROM trendradar.search_appearances a WHERE a.run_id=r.id
        ),
        unique_channels=coalesce(unique_channels, (
            SELECT count(DISTINCT a.channel_id) FROM trendradar.search_appearances a WHERE a.run_id=r.id
        ))
    WHERE r.archived_results IS NULL AND EXISTS (
        SELECT 1 FROM trendradar.search_appearances a WHERE a.run_id=r.id AND a.observed_at<=cutoff
    );

    DELETE FROM trendradar.engagement_snapshots WHERE observed_at<=cutoff;
    GET DIAGNOSTICS snapshots=ROW_COUNT;
    DELETE FROM trendradar.search_appearances WHERE observed_at<=cutoff;
    GET DIAGNOSTICS appearances=ROW_COUNT;
    DELETE FROM trendradar.discoveries WHERE discovered_at<=cutoff;
    DELETE FROM trendradar.videos v
    WHERE greatest(v.metadata_updated_at,v.last_seen_at,v.first_discovered_at)<=cutoff
      AND NOT EXISTS (SELECT 1 FROM trendradar.search_appearances a WHERE a.video_id=v.video_id)
      AND NOT EXISTS (SELECT 1 FROM trendradar.engagement_snapshots s WHERE s.video_id=v.video_id)
      AND NOT EXISTS (SELECT 1 FROM trendradar.discoveries d WHERE d.video_id=v.video_id);
    GET DIAGNOSTICS videos=ROW_COUNT;

    -- A recently rediscovered ID can still have an old cached metadata payload.
    UPDATE trendradar.videos SET title=NULL, description=NULL, transcript=NULL,
        transcript_status='not_requested', thumbnail_url=NULL, channel_name=NULL, channel_id=NULL,
        published_at=NULL, view_count=NULL, like_count=NULL, comment_count=NULL, has_captions=NULL,
        duration_iso8601=NULL, duration_seconds=NULL, shorts_status='unknown', availability='expired'
    WHERE metadata_updated_at<=cutoff AND availability!='expired';
    GET DIAGNOSTICS redacted=ROW_COUNT;

    UPDATE trendradar.api_requests SET
        parameters=(parameters::jsonb - 'id' - 'pageToken')::text, sanitized_at=retention_time
    WHERE requested_at<=cutoff AND sanitized_at IS NULL;
    GET DIAGNOSTICS requests=ROW_COUNT;
    UPDATE trendradar.search_pages SET reported_total=NULL
    WHERE observed_at<=cutoff AND reported_total IS NOT NULL;
    INSERT INTO trendradar.retention_audit(applied_at,cutoff_at,snapshots_removed,appearances_removed,
                                         videos_removed,videos_redacted,requests_redacted)
    VALUES (retention_time,cutoff,snapshots,appearances,videos,redacted,requests);
    UPDATE trendradar.collector_settings SET last_retention_at=retention_time WHERE id=1;
    RETURN true;
END
$retention$;
REVOKE ALL ON FUNCTION trendradar.apply_retention() FROM PUBLIC;

CREATE OR REPLACE FUNCTION trendradar.retention_scheduled()
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER
SET search_path TO pg_catalog, trendradar
AS $scheduled$
DECLARE
    scheduled boolean;
BEGIN
    IF to_regclass('cron.job') IS NULL THEN
        RETURN false;
    END IF;
    EXECUTE $$SELECT EXISTS (
        SELECT FROM cron.job WHERE jobname='trendradar-retention' AND active
          AND database=current_database() AND schedule='17 * * * *'
          AND command='SELECT trendradar.apply_retention()'
    )$$ INTO scheduled;
    RETURN scheduled;
END
$scheduled$;
REVOKE ALL ON FUNCTION trendradar.retention_scheduled() FROM PUBLIC;
COMMIT;
