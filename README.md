# TrendRadar

TrendRadar discovers YouTube videos by publication window and stores video records, search appearances, and separately timed engagement measurements. Production uses GitHub Actions and Supabase PostgreSQL. The Streamlit dashboard runs on localhost, and SQLite remains available for local development.

## Set up on macOS

Open this folder in VS Code and run these commands in its terminal. This project uses Python 3.11 or newer.

```sh
uv venv --python 3.11
uv pip install --python .venv/bin/python -r requirements.txt
cp -n .env.example .env
chmod 600 .env
```

With an existing Python 3.11 installation, you can use `python3.11 -m venv .venv` and `.venv/bin/python -m pip install -r requirements.txt` in place of the two `uv` commands.

1. Sign in to Google Cloud and select or create a project, such as `TrendRadar`. Enable the YouTube Data API v3 for that project. [YouTube Data API v3 in Google Cloud](https://console.cloud.google.com/apis/library/youtube.googleapis.com)
2. Open **APIs & Services → Credentials → Create credentials → API key**. Use a standard API key. Under **API restrictions**, restrict it to **YouTube Data API v3** and save. For local Python requests, use **None** for application restrictions unless you can restrict the key to your public IP address. [Google Cloud credentials](https://console.cloud.google.com/apis/credentials)
3. Open the Git-ignored `.env` file in VS Code. Paste the key after `YOUTUBE_API_KEY=` and save. Enter it directly in the file and keep it out of chat, shell commands, and source code.

## Production on GitHub Actions and Supabase

Follow the [production setup and verification guide](DEPLOYMENT.md) to provision an empty Supabase Free database and connect the dashboard. Launch the dashboard with:

```sh
.venv/bin/python -m streamlit run app.py
```

## Local development

For local development with SQLite, start the keyword-free worker in one VS Code terminal.

```sh
.venv/bin/python discovery.py schedule
```

Start Streamlit in a second terminal.

```sh
.venv/bin/python -m streamlit run app.py
```

[Open the dashboard](http://127.0.0.1:8501)

| Search | UTC cadence | Upload age | Sort |
| --- | --- | --- | --- |
| A · Fresh uploads | Every 30 minutes | 0–24 hours | Date |
| B · Developing popularity | Every 2 hours | 1–7 days | View count |
| C · Sustained popularity | Every 4 hours | 7–21 days | View count |

Each search sends `type=video`, `videoDuration=short`, and `maxResults=50`, with publication bounds anchored to the execution time. The worker claims the current UTC slot for each method when it starts. It skips older missed slots, keeps the recorded history, and marks interrupted runs for inspection. The database and a Mac-compatible process lock prevent competing collectors from running.

Use **Pause collection** or **Resume collection** under **Collection Controls**. An active search can finish when paused. Press **Ctrl+C** in the worker terminal to stop the process. A restart respects the saved pause state. Collection requires a running worker and an awake Mac. The dashboard can be closed and reopened independently.

Use **Queue Search A**, **B**, or **C** in Collection Controls for an individual search. The worker picks it up when available and merges a queued manual request with a due slot of the same method. When the worker is stopped, run a single search in the terminal.

```sh
.venv/bin/python discovery.py run A --first-page-only
```

Omit `--first-page-only` to allow the configured pagination. The dashboard’s **Refresh dashboard** button reloads local records, status, and schedules.

## Dashboard pages

| Page | What it shows |
| --- | --- |
| Overview | Unique videos, appearances, channels, recent discoveries, local request budget, worker status, next runs, and daily activity |
| Video Explorer | Thumbnail and video links, filters and global sorting, filtered CSV export, and a selected video’s sequence of appearances, API positions and measured engagement |
| Search History | Paged A/B/C executions, time bounds, statuses, request details, and each run’s returned videos in API order |
| Discovery Analytics | Daily collection counts, distinct channels, rediscovery rates, first-observation ages, observed view counts, and pagination yield by method |
| Collection Controls | Worker health, recent failures, queued searches, pause and resume, and local budget and pagination settings |

Pick the display time zone in the sidebar. The underlying events are stored in UTC. The video table lets you filter by legacy category or query as well as the new A/B/C methods. **Confirmed Short** uses YouTube’s Shorts-specific thumbnail. **Shorts candidate** uses a positive duration of at most three minutes. Other and missing durations stay visible for auditing the raw search. Missing counts and transcripts remain blank. [YouTube search parameters](https://developers.google.com/youtube/data/reference/rest/v3/search/list#videoDuration) · [Shorts eligibility](https://support.google.com/youtube/answer/15424877) · [Caption download permissions](https://developers.google.com/youtube/data/reference/rest/v3/captions/download)

## Budget and pagination

The three schedules make up to 66 first-page requests on a normal 24-hour day. The local cap defaults to 100 Search Queries calls per Pacific quota day. Set it to your project’s actual allowance for this worker. External consumers of the same key are outside the local request ledger. Search attempts, including retries, are booked before sending. `videos.list` uses the general quota bucket and gets separate counts. [YouTube quota calculator](https://developers.google.com/youtube/data/determine_quota_cost) · [Google Cloud quota console](https://console.cloud.google.com/apis/api/youtube.googleapis.com/quotas)

Optional pages require an official next-page token, a full previous page, at least the configured number of new IDs, and at least 20% new among IDs distinct to that page and run. The default is two pages maximum, at least five new IDs, and ten calls held back from pagination. Scheduled first pages still due that Pacific day get priority. Temporary network or server errors retry at most twice with backoff. Google daily quota errors pause API requests until Pacific midnight. Rate-limit errors pause for 15 minutes. Each response, retry, and skipped search has a local record.

## Storage and measurement history

| Table | Relationship and purpose |
| --- | --- |
| `videos` | One canonical row per YouTube ID, with upload, first discovery, last appearance and last metadata times |
| `discoveries` | Legacy keyword-query records linked to saved videos |
| `search_runs` | One execution or queued request, including its method, window, sort and outcome |
| `search_pages` | Returned pages for a run, with yield, response time and token availability |
| `search_appearances` | One row per returned video position in a run, linked to its page and video |
| `engagement_snapshots` | One measured metrics row per video and successful metadata request, tagged with its source |
| `api_requests` | Local attempt ledger with sanitized errors and request parameters |
| `collector_settings` | Local caps, queue control, backoff and worker health |

A search appearance records when YouTube reported a result and its exact position. It joins to a measurement made in the same run, which has its own timestamp. Several appearances of the same video within a run may share one batch measurement. Each later discovery run or explicit refresh can add a new measurement. Old observations are never filled from current metrics. Migration preserves the legacy dataset and query records and uses their original recorded collection times. A/B/C positions and snapshots begin when the new collector actually observes them.

### YouTube retention and display

Public API data has a standard 30-day retention limit. Production schedules an audited, database-side cleanup with a 29-day cutoff to allow for scheduling delays. Streamlit reads the data and does not run retention. Retention removes expired individual observations and keeps operational run totals without video IDs. The local development worker handles SQLite cache maintenance separately. See [retention and the approval process](DEPLOYMENT.md#retention-and-multi-month-research).

## Legacy commands

With the automated worker stopped, the original explicit keyword workflow is available as `collector.py collect`. The refresh action records new snapshots for returned videos. The legacy export writes the saved Shorts and candidates to `exports/videos.csv`.

```sh
.venv/bin/python collector.py collect --target 405 --max-search-requests 4
.venv/bin/python collector.py refresh
.venv/bin/python collector.py export
```


## Tests

```sh
.venv/bin/python -m unittest discover -s tests -v
```

The suite uses mocked YouTube responses and temporary databases. The local database, backups, and exports are Git-ignored.
