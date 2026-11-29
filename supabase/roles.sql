-- Run as an administrator. Set passwords interactively using psql's \password.
BEGIN;
DO $roles$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='trendradar_collector') THEN
        CREATE ROLE trendradar_collector LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='trendradar_dashboard') THEN
        CREATE ROLE trendradar_dashboard LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
    END IF;
END
$roles$;

GRANT USAGE ON SCHEMA trendradar TO trendradar_collector, trendradar_dashboard;
GRANT SELECT ON ALL TABLES IN SCHEMA trendradar TO trendradar_collector, trendradar_dashboard;
GRANT INSERT, UPDATE ON trendradar.videos, trendradar.search_runs, trendradar.api_requests,
    trendradar.search_pages, trendradar.search_appearances, trendradar.engagement_snapshots,
    trendradar.cloud_jobs TO trendradar_collector;
GRANT UPDATE ON trendradar.collector_settings TO trendradar_collector;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA trendradar TO trendradar_collector;
GRANT EXECUTE ON FUNCTION trendradar.apply_retention() TO trendradar_collector;
GRANT EXECUTE ON FUNCTION trendradar.retention_scheduled() TO trendradar_collector;
GRANT EXECUTE ON FUNCTION trendradar.queue_search(text) TO trendradar_dashboard;
GRANT UPDATE (paused, daily_budget, reserve, max_pages, min_new_ids)
    ON trendradar.collector_settings TO trendradar_dashboard;
COMMIT;
