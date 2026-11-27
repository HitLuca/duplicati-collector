# duplicati-collector

Self-hosted receiver for Duplicati HTTP reports: SQLite-backed dashboard of
per-machine backup jobs, Gotify/SMTP alerts, weekly digest. FastAPI + Jinja,
server-rendered, single container. See HANDOFF.md for research/roadmap; this
file is the quick operating guide.

## Commands

| Command | Description |
|---------|-------------|
| `uv sync` | Create `.venv` (Python 3.12) and install deps |
| `uv run pytest -q` | Run tests (`tests/`) |
| `uv run ruff check` | Lint (line-length 100) |
| `uv run uvicorn app.main:app --host 0.0.0.0 --port 8210` | Run locally (DATA_DIR defaults `./data`) |
| `docker compose up -d --build` | Build + run (8210:8080, `env_file: .env`) |

## Architecture

```
app/main.py      # FastAPI app: routes, SQLite schema + migration, digest, stale watcher, Jinja filters
app/reports.py   # parse_payload: real Data/Extra/metadata JSON + form-encoded -> fields
app/alerts.py    # gotify() + telegram() + notify() + smtp_send() (stdlib, no runtime deps)
app/config.py    # config.get(): UI-saved settings (SQLite) override env vars
app/static/      # app.css (self-contained; no CDN — must work offline on the NAS)
app/templates/   # base.html (left-sidebar shell) + index/history/digest/settings
tests/           # test_app / test_reports / test_format + fixtures/
```

## Gotchas

- **Real payload shapes differ from the docs' template keys.** Completion report: machine/job in top-level `Extra` (`machine-name`, `backup-name`); result/duration in `Data`; versions = `Data.BackendStatistics.BackupListCount`. Live status: identity in `metadata.machineName`/`metadata.backupName`. The parser searches `Extra`/`metadata`/`Data`, not just top level — don't "simplify" that away.
- **Adding a `reports` column needs two edits:** the `_SCHEMA` string AND an `ALTER TABLE ... ADD COLUMN` migration in `create_app` (existing DBs won't get it otherwise).
- **`uv run uvicorn` does NOT load `.env`.** Pass `--env-file .env` or export vars. Compose uses `env_file: .env`.
- `/report`, `/live`, `/digest/run` require `?token=` == `REPORT_TOKEN`; if `REPORT_TOKEN` is unset, ingestion is **unauthenticated**. Read routes (`/`, `/job`, `/digest`, `/health`) are unauthenticated — keep the service LAN-only.
- Display formatting is Jinja filters `ago` and `shortdur`, registered in `create_app`; use them in templates rather than inline formatting.
- `PORT` env is **not** wired (Dockerfile hardcodes `--port 8080`).
- SMTP sends only the weekly digest; failure/stale alerts go to Gotify **and Telegram** (`alerts.notify`).
- Alert config is read via `config.get` (`app/config.py`): UI-saved values in the SQLite `settings` table override env. To add a settable option: add its env name to `_UI_SETTINGS` in `main.py`, add a field in `settings.html`, and read it with `config.get`.
- `/settings` (GET/POST) is token-gated with `REPORT_TOKEN`; the sidebar link itself carries no token, the page shows an unlock form first. Per-machine Duplicati URLs are saved there (`machine_urls` table, DB overrides `DUPLICATI_URLS`); a machine with no URL shows a "Set URL" link on the dashboard instead of "Open Duplicati".
- Every `TemplateResponse` must pass `active`, `machines`, `healthy` (the `base.html` sidebar needs them).

## Environment (`.env.example` is the template; `.env` is gitignored)

- `REPORT_TOKEN` — shared secret in Duplicati report URLs (also unlocks `/settings`)
- `DATA_DIR` — SQLite dir (`/data` in container)
- `GOTIFY_URL`, `GOTIFY_TOKEN`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
- `ALERT_RESULTS` (default `Error,Fatal`), `STALE_HOURS` (24), `STALE_CHECK_SECONDS` (300)
- `SMTP_HOST/PORT/USER/PASS/FROM/TO` (weekly digest email)
- `WEEKLY_DIGEST` (`off`|`dashboard`|`dashboard+email`), `WEEKLY_DIGEST_DAY` (0=Mon)
- `DUPLICATI_URLS` — default `machine=url,...` for "Open Duplicati" buttons; per-machine URLs saved on the Settings page land in the SQLite `machine_urls` table and override this.

Alert settings (Gotify/Telegram/SMTP/rules/digest) can also be saved from `/settings`
(stored in the SQLite `settings` table) and **override** these env values.
