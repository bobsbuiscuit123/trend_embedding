-- Supabase Cron runs hourly even when collection is paused or GitHub is delayed.
CREATE EXTENSION IF NOT EXISTS pg_cron;
SELECT cron.schedule('trendradar-retention', '17 * * * *', 'SELECT trendradar.apply_retention()');
