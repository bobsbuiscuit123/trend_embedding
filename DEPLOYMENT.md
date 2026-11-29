# Deploy TrendRadar on the free tiers

The production schema starts with zero videos, search executions, appearances, and engagement snapshots. SQLite remains a development database and the production workflow has no import path for its test data.

## 1. Create the database

1. Open the Supabase project dashboard. Use an empty project dedicated to TrendRadar in a **Free** organization, or create one on that plan. Store its administrator database password securely. [Supabase project dashboard](https://supabase.com/dashboard/projects) · [Free plan](https://supabase.com/pricing)
2. In the project’s **SQL Editor**, run [schema.sql](supabase/schema.sql), [roles.sql](supabase/roles.sql), and [cron.sql](supabase/cron.sql) in that order. Each is safe to reapply. Check that **Integrations → Cron** shows an active `trendradar-retention` job. The collector checks for this schedule before accepting a smoke or recurring run. [Supabase Cron](https://supabase.com/docs/guides/cron)
3. In the project’s **Connect** dialog, choose **Session pooler**. Copy the host, port `5432`, database `postgres`, and admin username of the form `postgres.PROJECT_REF`. Use the Supabase-provided database CA if your endpoint needs it. [Supabase database connections and SSL](https://supabase.com/docs/guides/database/connecting-to-postgres#shared-pooler-session-mode)
4. Set separate strong passwords for the two application roles through `psql`. Substitute your host and project reference in these non-secret terminal values. Enter the admin password when prompted. Enter each application role password at its own prompt.

```sh
export PGHOST='POOLER_HOST' PGPORT=5432 PGDATABASE=postgres PGUSER='postgres.PROJECT_REF'
export PGSSLMODE=verify-full
export PGSSLROOTCERT="$(.venv/bin/python -m certifi)"
/opt/homebrew/opt/postgresql@17/bin/psql -W
```

If Supabase supplies a different CA for the selected endpoint, set `PGSSLROOTCERT` to the downloaded file. Inside `psql`, run:

```text
\password trendradar_collector
\password trendradar_dashboard
\q
```

The app connects through the same session-pooler endpoint using each role’s own username and password. The session mode preserves the database advisory lock. The dashboard role can read records, update collection settings, and enqueue a search through a restricted database function. The collector role can write observations and call the restricted retention function. Keep the admin password for administrative access only.

## 2. Connect GitHub Actions and Streamlit

In the repository open **Settings → Secrets and variables → Actions → Secrets**. Configure `YOUTUBE_API_KEY` and `TREND_COLLECTOR_DATABASE_URL`. Use the following template for the collector URL. Percent-encode any reserved characters in the role password. Enter values through the GitHub settings form or an authenticated secrets CLI. [GitHub Actions secrets](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets)

```text
postgresql://trendradar_collector.PROJECT_REF:ENCODED_PASSWORD@POOLER_HOST:5432/postgres
```

In the Git-ignored local `.env` file set `TREND_DASHBOARD_DATABASE_URL` using the separate dashboard role. Keep the file readable only by your local account.

```text
TREND_DASHBOARD_DATABASE_URL=postgresql://trendradar_dashboard.PROJECT_REF:ENCODED_PASSWORD@POOLER_HOST:5432/postgres
```

```sh
chmod 600 .env
uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/python -m streamlit run app.py
```

The driver requires hostname-verifying TLS. For a private CA, set `TREND_PG_SSLROOTCERT` to the file before launching Streamlit. On GitHub, place the CA PEM text in the optional `TREND_PG_CA_PEM` secret.

## 3. Verify, then enable recurring collection

1. Leave the GitHub Actions repository variable `TREND_COLLECTION_ENABLED` unset and leave collection paused in the database. In **Actions → TrendRadar collection → Run workflow**, select `check`. Read the log and verify that the five TrendRadar data tables contain zero rows. The schema uses independent keys and foreign keys for videos, search runs, result positions, and metadata snapshots.
2. Dispatch `smoke` with method `A`. This explicit test can run while the database pause is set. It requests one search page and at most one batch of video details, plus bounded retries if YouTube has a transient error. A successful smoke run requires a stored video appearance with a measurement. Inspect the GitHub result, verify the first records in Supabase, and check the same video in Streamlit **Video Explorer**, **Search History**, and its **Discovery timeline**.
3. After verification, add a repository variable `TREND_COLLECTION_ENABLED` with value `true` under **Settings → Secrets and variables → Actions → Variables**. In Streamlit **Collection Controls**, set the daily cap to the quota you can allocate to TrendRadar and click **Resume collection**. Stop a legacy local collector if one is running so it does not spend the same YouTube project quota.

The workflow runs at :07 and :37 UTC and selects the latest outstanding A/B/C slots. A delayed start records its chosen slot and actual execution time. A skipped trigger can leave a gap, and missed slots are shown as unrecorded. Persistent slot uniqueness and a database lock prevent duplicates. GitHub job reruns preserve the request ledger, so attempts that might have reached YouTube still count. Recovery marks abandoned work as interrupted and preserves transactions already committed. GitHub can disable scheduled workflows in inactive public repositories after 60 days. [GitHub scheduled workflow behavior](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule) · [YouTube quota limits](https://developers.google.com/youtube/data/determine_quota_cost)

Use **Collection Controls** to pause or resume work. A queued A/B/C request runs on the next enabled tick if the quota permits. Use **Actions → TrendRadar collection** for logs or a manual dispatch. **Collection Controls** reports recent GitHub jobs, delay, runtime, retention, and database usage. Inspect tables with the Supabase SQL Editor using the `trendradar` schema.

## Retention and multi-month research

The earlier SQLite cleanup cleared expired values in place and could run during a dashboard load. The production dashboard only reads observations. An explicit Supabase Cron job runs hourly, including while collection is paused, and the GitHub worker also runs retention before collecting. A fixed **29-day cutoff** leaves a margin under the standard requirement to refresh or delete non-authorized API data within 30 days. After the cutoff, production removes individual search positions and engagement snapshots, removes IDs that have aged out, and clears stale metadata, request ID lists, pagination tokens, and reported totals. Run outcomes, request counts, timing, and aggregate collection counters remain. The `trendradar.retention_audit` table records the date, cutoff, and affected row counts. Review it and Supabase Cron run history if collection or the database has been offline. Apply the same retention rules to any local exports and database copies. [YouTube API data retention policy](https://developers.google.com/youtube/terms/developer-policies#e-handling-youtube-data-and-content)

**The default window cannot support multi-month per-video engagement analysis.** Google’s standard **YouTube API Services Quota Extension and Compliance Audit** form is also the application path for eligible storage or derived-metrics uses. Choose **Analytics & Reporting** in section 5, describe the TrendRadar use case, what data you need, and the requested retention period. Google describes up to **36 calendar months** for certain approved statistical data. Video titles, creator names, and descriptions still have a 30-day refresh or deletion requirement under those additional policies. Confirm whether the approval covers the specific snapshots and search-result history you need before changing retention. [Audit process and application form](https://developers.google.com/youtube/data/guides/quota_and_compliance_audits) · [Additional storage and derived-metrics policies](https://developers.google.com/youtube/terms/derived-metrics-policy)

## Free-tier limits

Standard Linux runners in a public repository are free. The workflow uses the standard runner, a short timeout, and no uploaded artifacts. For an account-wide guard, open **GitHub Settings → Billing & licensing → Budgets and alerts** and enable **Stop usage when budget limit is reached** for metered Actions usage if available on your account. [GitHub Actions pricing](https://docs.github.com/en/actions/concepts/billing-and-usage) · [Spending budgets](https://docs.github.com/en/billing/how-tos/set-up-budgets)

Supabase Free currently allows two active projects, 500 MB database size per project, 5 GB egress, and shared compute. Free projects can pause after a week of inactivity and have limited platform log retention. The worker checks database size and holds collection at 400 MiB, while retention remains scheduled. Check **Organization → Usage** for plan usage, and the project’s **Cron** page for retention runs. [Supabase plan limits](https://supabase.com/pricing)

## Local verification

Run `.venv/bin/python -m unittest discover -s tests -v`. To include the PostgreSQL integration test, point `TREND_TEST_POSTGRES_DSN` at a fresh localhost-only disposable database named `trendradar_test_…`. The suite uses mocked YouTube replies and does not write to the hosted database.
