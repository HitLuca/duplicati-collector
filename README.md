<!--
Readme template based on linuxserver.io conventions:
https://github.com/linuxserver/docker-plex
-->

[![Docker Pulls](https://img.shields.io/docker/pulls/hitluca94/duplicati-collector.svg?logo=docker&style=for-the-badge)](https://hub.docker.com/repository/docker/hitluca94/duplicati-collector)
[![Docker Image Size](https://img.shields.io/docker/image-size/hitluca94/duplicati-collector/latest?logo=docker&style=for-the-badge)](https://hub.docker.com/repository/docker/hitluca94/duplicati-collector)
[![CI](https://img.shields.io/github/actions/workflow/status/HitLuca/duplicati-collector/ci.yml?branch=main&style=for-the-badge&label=lint%20%26%20tests)](https://github.com/HitLuca/duplicati-collector/actions)
[![GitHub Tag](https://img.shields.io/github/v/tag/HitLuca/duplicati-collector?style=for-the-badge)](https://github.com/HitLuca/duplicati-collector/tags)

<img src="app/static/icon.svg" width="96" height="96" alt="duplicati-collector icon">

# duplicati-collector

Self-hosted receiver for [Duplicati](https://duplicati.com) HTTP reports — a single-container
replacement for the hosted app.duplicati.com console. It collects the reports Duplicati already
sends, stores them in SQLite, and shows a per-machine dashboard of backup jobs with live status,
failure details, and result streaks. It alerts via Gotify, Telegram, and SMTP email when a backup
fails or goes stale, and compiles a weekly digest (dashboard and/or email).

This is an independent project, not affiliated with Duplicati Inc. The icon is adapted from
[Duplicati's](https://github.com/duplicati/duplicati) ([MIT](app/static/icon.LICENSE.txt)).

The UI is server-rendered and self-contained (no CDN), so it works fully offline on a LAN/NAS.

- **Docker image:** [https://hub.docker.com/repository/docker/hitluca94/duplicati-collector](https://hub.docker.com/repository/docker/hitluca94/duplicati-collector)
- **Source:** [github.com/HitLuca/duplicati-collector](https://github.com/HitLuca/duplicati-collector)
- **Duplicati reporting docs:** [docs.duplicati.com — HTTP notifications](https://docs.duplicati.com/monitoring-and-notifications/sending-reports-via-email/sending-http-notifications)

## Features

- **Report ingestion** — `POST /report` (completion reports) and `POST /live` (live status while
  a backup runs), JSON or form-encoded, parsed defensively across Duplicati payload variants.
  Raw payloads are always stored.
- **Dashboard** (`/`) — machines grouped with jobs, KPIs (machines, jobs, needs-attention, last
  seen), per-job result streak bars, version counts, uploaded/examined sizes, durations, and
  failure details (errors, warnings, exception) as an expandable line under each job. Flagged jobs
  say why they need attention and what clears the flag.
- **Live status** — jobs currently running show as "Running" (live reports expire after 5 min).
- **Job history** (`/job?machine=…&job=…`) — last 100 reports per job, with details.
- **Alerts** — per-report alerts on configurable results (default `Error,Fatal`) plus a stale-job
  watcher that alerts once when a job stops reporting Success. Channels: **Gotify**, **Telegram**,
  **SMTP email**, each with an enable toggle and a "Send test" button on the Settings page.
- **Readable notifications** — status icon in the title, one fact per line (operation, duration,
  sizes, versions) and a bulleted list of up to 5 messages; email also gets an HTML version.
- **Stale detection** — global `STALE_HOURS` limit, overridable by a per-job **backup frequency**
  (hours, days, weeks, or months) so a biweekly job isn't judged by the daily default. A report
  that arrives slightly late is fine: alerts wait a configurable grace period (default 1 hour,
  or 15 minutes when the frequency is under a day).
- **Weekly digest** — `off` | `dashboard` | `dashboard+email`, on a chosen weekday after 06:00;
  also viewable anytime at `/digest` and triggerable manually via `POST /digest/run?token=…`.
- **Health endpoint** — `GET /health` returns `200 {"status":"ok"}` or `503 {"status":"stale"}`,
  ready for Uptime Kuma / healthchecks.io.
- **Settings UI** (`/settings`, sign in with the account created on first visit) — alert channels, results,
  stale thresholds, digest schedule, per-job backup frequency, per-machine "Open Duplicati" URLs,
  and password change (which signs out every other device).
  Saved in SQLite; a **blank field falls back to the `.env` value**.

## Screenshots

The dashboard groups every job under its machine, with result streaks and the reason a job needs
attention:

![Dashboard](docs/screenshots/dashboard.png)

| Job history | Weekly digest |
| --- | --- |
| ![Job history](docs/screenshots/history.png) | ![Weekly digest](docs/screenshots/digest.png) |

Settings covers alert rules, per-job backup frequency, notification channels and the account
(password change signs out every other device):

<img src="docs/screenshots/settings.png" width="640" alt="Settings">

## Supported Architectures

Built for `linux/amd64` and `linux/arm64` (via QEMU in CI), so it runs on x86 NAS boxes and
Raspberry Pi alike.

| Architecture | Status |
| ------------ | ------ |
| `linux/amd64` | ✅ |
| `linux/arm64` | ✅ |

## Usage

The container listens on **8080** internally; the examples map it to host port **8210**.

### docker-compose (recommended)

```yaml
services:
  duplicati-collector:
    image: hitluca94/duplicati-collector:latest
    container_name: duplicati-collector
    ports:
      - "8210:8080"
    env_file:
      - .env            # copy .env.example -> .env and fill in (see Parameters below)
    environment:
      DATA_DIR: /data
    volumes:
      - ./data:/data    # SQLite database lives here — keep it persistent
    restart: unless-stopped
```

```bash
cp .env.example .env   # then edit: set REPORT_TOKEN at minimum
docker compose up -d
```

The dashboard is then at `http://<host>:8210/`.

### docker cli

```bash
docker run -d \
  --name duplicati-collector \
  -p 8210:8080 \
  --env-file .env \
  -e DATA_DIR=/data \
  -v "$PWD/data:/data" \
  --restart unless-stopped \
  hitluca94/duplicati-collector:latest
```

### Without Docker

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env   # then edit: set REPORT_TOKEN at minimum
uv run uvicorn app.main:app --host 0.0.0.0 --port 8210 --env-file .env
```

The database goes to `DATA_DIR` (`./data` by default) and the dashboard is at
`http://<host>:8210/`. Without `--env-file`, export the variables yourself — uvicorn from
`uv run` does not read `.env` automatically.

## Parameters

### Environment variables

All alert/digest settings can also be changed from the `/settings` page (stored in SQLite,
overrides env). A blank field there means "use the env value".

| Variable | Default | Function |
| -------- | ------- | -------- |
| `REPORT_TOKEN` | *(unset)* | Shared secret. Must match `?token=…` in every Duplicati report URL. **If unset, ingestion is unauthenticated** — always set it and keep the service LAN-only. |
| `DATA_DIR` | `./data` | Directory for `reports.db`. Use `/data` in the container. |
| `ALERT_RESULTS` | `Error,Fatal` | Comma-separated parsed results that trigger a per-report alert (add `Success` to test every channel). |
| `GOTIFY_URL` / `GOTIFY_TOKEN` / `GOTIFY_ENABLED` | *(blank)* | Gotify push. The channel sends only when `GOTIFY_ENABLED=1`. |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` / `TELEGRAM_ENABLED` | *(blank)* | Telegram push (bot from @BotFather; chat id via `getUpdates`). `TELEGRAM_ENABLED=1` enables it. |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASS` / `SMTP_FROM` / `SMTP_TO` / `SMTP_ENABLED` | *(blank)* | Email alerts + weekly digest. Port 587 with STARTTLS; for Gmail use an app password. `SMTP_ENABLED=1` enables it. |
| `STALE_HOURS` | `24` | Global limit: a job with no `Success` report within this window plus grace is "stale" (red on dashboard, 503 on `/health`, one alert). Overridden by a per-job backup frequency. |
| `STALE_CHECK_SECONDS` | `300` | How often the stale watcher runs. |
| `STALE_GRACE_MINUTES` | `15` | Slack after the limit when the job's frequency is under 24 hours. |
| `STALE_GRACE_HOURS` | `1` | Slack after the limit when the job's frequency is 24 hours or more. |
| `WEEKLY_DIGEST` | `off` | `off` \| `dashboard` \| `dashboard+email`. |
| `WEEKLY_DIGEST_DAY` | `0` | Weekday the digest is sent (after 06:00); `0`=Mon … `6`=Sun. |
| `DUPLICATI_URLS` | *(blank)* | Default "Open Duplicati" links: `machine=url,machine=url`. Per-machine URLs set in the UI override this. Keys must match the machine name Duplicati reports. |
| `LOG_LEVEL` | `INFO` | Logging level; alert-send failures are logged on the `duplicati-collector` logger (`docker logs duplicati-collector`). |

### Volumes

| Volume | Function |
| ------ | -------- |
| `/data` | SQLite database (`reports.db`), UI-saved settings, machine URLs, per-job backup frequency. **Back this up / keep it persistent.** |

## Duplicati setup

Point each Duplicati backup at the collector (per job, or globally in the Duplicati server env).
In the Duplicati Docker container these map to `DUPLICATI__…` env vars, e.g.:

```bash
# Completion report (form-encoded or JSON) — required for the dashboard
DUPLICATI__SEND_HTTP_URL="http://<collector-host>:8210/report?token=$REPORT_TOKEN"
# or JSON with multiple URLs (semicolon-separated, Duplicati >= 2.0.9.106):
DUPLICATI__SEND_HTTP_JSON_URLS="http://<collector-host>:8210/report?token=$REPORT_TOKEN"
# Live "running" status (Duplicati >= 2.4.0) — optional, powers the "Running" badges
DUPLICATI__HTTP_REPORT_STATUS_URL="http://<collector-host>:8210/live?token=$REPORT_TOKEN"
DUPLICATI__HTTP_REPORT_STATUS_INTERVAL="30s"
```

Advanced options on the job: `--send-http-url`, `--send-http-form-urls`, `--send-http-json-urls`,
`--http-report-status-url`, `--http-report-status-interval` (see the
[Duplicati HTTP notification docs](https://docs.duplicati.com/monitoring-and-notifications/sending-reports-via-email/sending-http-notifications)).

## Application setup

| Page / endpoint | What it does |
| --------------- | ------------ |
| `/` | Dashboard: machines → jobs, KPIs, streaks, live status, failure details, "Open Duplicati" links. |
| `/job?machine=X&job=Y` | Last 100 reports for one job, with full details. |
| `/digest` | Last 7 days, summarized per machine/job (success/warning/error counts). |
| `/settings` | Alert channels + test buttons, alert results, stale hours, digest schedule, per-job backup frequency (with unit selector), machine Duplicati URLs. Requires sign-in. |
| `/login` | Sign in; the first visit creates the account. **Claim it yourself right after installing** — anyone who reaches the port first can. |
| `/health` | `200 ok` / `503 stale` JSON — wire to Uptime Kuma or healthchecks.io. |

Security notes:

- `/report`, `/live` and `/digest/run` require `?token=` == `REPORT_TOKEN`; `/settings` requires a
  signed-in account (session cookie).
- The read pages (`/`, `/job`, `/digest`, `/health`) are unauthenticated — **keep the container
  LAN-only** (don't publish the port).
- If `REPORT_TOKEN` is unset, ingestion is open to anyone who can reach the port.
- Forgot the settings password? Run
  `docker compose exec collector python -m app.reset_password [username]` (prompts for the new
  password, signs out all sessions). Locally: `uv run python -m app.reset_password`.

## Updating

### Via Docker Compose

```bash
docker compose pull
docker compose up -d
```

### Via Docker Run

```bash
docker pull hitluca94/duplicati-collector:latest
docker stop duplicati-collector && docker rm duplicati-collector
# re-run the same `docker run` command from Usage
```

The SQLite data in `/data` is untouched by updates; the schema migrates itself on startup.

## Image tags

Published automatically by GitHub Actions on every `v*` tag push:

| Tag | Example | Description |
| --- | ------- | ----------- |
| `latest` | `hitluca94/duplicati-collector:latest` | Most recent release. |
| semver | `1.2.3` | Exact version from a `v1.2.3` tag. |
| major.minor | `1.2` | Latest patch of that minor line. |

## Building locally (development)

```bash
uv sync                                        # Python 3.12 venv + deps
docker compose up -d --build                   # build the image from source
# or run without Docker:
uv run uvicorn app.main:app --host 0.0.0.0 --port 8210 --env-file .env   # uv does NOT load .env by itself
uv run pytest -q                               # tests
uv run ruff check                              # lint
```

## Support

- **Logs:** `docker logs duplicati-collector` — set `LOG_LEVEL=DEBUG` for more; alert-send
  failures are always logged.
- **Issues / feature requests:** [GitHub Issues](https://github.com/HitLuca/duplicati-collector/issues)
- **Docker Hub page:** [hub.docker.com/repository/docker/hitluca94/duplicati-collector](https://hub.docker.com/repository/docker/hitluca94/duplicati-collector)
