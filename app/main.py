"""duplicati-collector: receive Duplicati reports, show status, expose health."""

import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import tomllib
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import alerts, config
from .auth import hash_password, verify_password
from .reports import human_size, parse_payload, problem_lines, short_duration

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

LIVE_TTL_SECONDS = 300
SESSION_COOKIE = "duplicati_session"
SESSION_DAYS = 30

_SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at REAL NOT NULL,
    machine TEXT, job TEXT, operation TEXT, result TEXT,
    duration TEXT, uploaded TEXT, examined TEXT, versions TEXT, message TEXT,
    details TEXT, raw TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS machine_urls (
    machine TEXT PRIMARY KEY,
    url TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS job_intervals (
    machine TEXT NOT NULL,
    job TEXT NOT NULL,
    hours REAL NOT NULL,
    PRIMARY KEY (machine, job)
);
CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    expires REAL NOT NULL
);
"""

# Env names that can be set from the Settings page (saved to SQLite, override env).
_UI_SETTINGS = (
    "ALERT_RESULTS", "STALE_HOURS", "STALE_GRACE_MINUTES", "STALE_GRACE_HOURS",
    "GOTIFY_URL", "GOTIFY_TOKEN", "GOTIFY_ENABLED",
    "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_ENABLED",
    "SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASS", "SMTP_FROM", "SMTP_TO", "SMTP_ENABLED",
    "WEEKLY_DIGEST", "WEEKLY_DIGEST_DAY",
)

# Duplicati parsed-result values, in order, for the alert combobox.
_RESULT_TYPES = ("Success", "Warning", "Error", "Fatal")


def _env_machine_urls() -> dict[str, str]:
    """Parse DUPLICATI_URLS ("machine=url, machine=url") from the environment."""
    urls = {}
    for part in re.split(r"[;,\n]", os.environ.get("DUPLICATI_URLS", "")):
        name, sep, url = part.strip().partition("=")
        if sep and name.strip() and url.strip():
            urls[name.strip()] = url.strip()
    return urls


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "?").lower()).strip("-") or "machine"


def _group_by_machine(rows: list[dict], urls: dict[str, str]) -> list[dict]:
    """Group dashboard rows under their machine, attaching the optional UI URL."""
    groups, index = [], {}
    for row in rows:
        machine = row["machine"]
        if machine not in index:
            index[machine] = {
                "machine": machine, "slug": _slug(machine),
                "url": urls.get(machine), "rows": [],
            }
            groups.append(index[machine])
        index[machine]["rows"].append(row)
    return groups


_AGO_UNITS = (("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1))


def _app_version() -> str:
    if env := os.environ.get("APP_VERSION"):
        return env
    try:
        with open(Path(__file__).resolve().parent.parent / "pyproject.toml", "rb") as f:
            return tomllib.load(f)["project"]["version"]
    except (OSError, KeyError):
        return "dev"


def _ago(seconds: float) -> str:
    """Humanize an elapsed duration: "2 days, 3 hours ago"."""
    s = int(max(0, seconds))
    if s < 1:
        return "just now"
    parts = []
    for name, size in _AGO_UNITS:
        if s >= size:
            n, s = divmod(s, size)
            parts.append(f"{n} {name}{'' if n == 1 else 's'}")
    return ", ".join(parts[:2]) + " ago"


def create_app() -> FastAPI:
    data_dir = Path(os.environ.get("DATA_DIR", "./data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(data_dir / "reports.db", check_same_thread=False)
    db.executescript(_SCHEMA)
    if "versions" not in {r[1] for r in db.execute("PRAGMA table_info(reports)")}:
        db.execute("ALTER TABLE reports ADD COLUMN versions TEXT")
    if "details" not in {r[1] for r in db.execute("PRAGMA table_info(reports)")}:
        db.execute("ALTER TABLE reports ADD COLUMN details TEXT")
    # Blank overrides shadow .env; drop them so env values take effect (an empty
    # field in the UI now means "fall back to env / default").
    db.execute("DELETE FROM settings WHERE value = ''")
    db.commit()
    config.load(dict(db.execute("SELECT key, value FROM settings").fetchall()))
    lock = threading.Lock()
    live = {}  # (machine, job) -> (received_at, parsed fields)
    templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
    templates.env.filters["ago"] = _ago
    templates.env.filters["shortdur"] = short_duration
    templates.env.filters["size"] = human_size
    templates.env.globals["problem_lines"] = problem_lines
    # Cache buster: browsers otherwise keep the previous release's stylesheet.
    css = Path(__file__).parent / "static" / "app.css"
    templates.env.globals["css_version"] = int(css.stat().st_mtime)
    templates.env.globals["version"] = _app_version()
    app = FastAPI(title="duplicati-collector")
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")

    def token_valid(token: str | None) -> bool:
        expected = os.environ.get("REPORT_TOKEN")
        return not expected or token == expected

    def check_token(token: str | None) -> None:
        if not token_valid(token):
            raise HTTPException(403, "bad token")

    # UI account + session (settings are written without the report token)
    def has_account() -> bool:
        with lock:
            return db.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None

    def session_user(request: Request) -> str | None:
        token = request.cookies.get(SESSION_COOKIE)
        if not token:
            return None
        with lock:
            row = db.execute(
                "SELECT username, expires FROM sessions WHERE token = ?", (token,)
            ).fetchone()
        return row[0] if row and row[1] > time.time() else None

    def start_session(username: str, next_url: str = "/settings") -> RedirectResponse:
        token = secrets.token_urlsafe(32)
        with lock:
            db.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
            db.execute(
                "INSERT INTO sessions (token, username, expires) VALUES (?, ?, ?)",
                (token, username, time.time() + SESSION_DAYS * 86400),
            )
            db.commit()
        response = RedirectResponse(next_url, status_code=303)
        response.set_cookie(
            SESSION_COOKIE, token, max_age=SESSION_DAYS * 86400,
            httponly=True, samesite="lax", path="/",
        )
        return response

    def login_page(request: Request, error: str = "", status_code: int = 200):
        return templates.TemplateResponse(request, "login.html", {
            "setup": not has_account(), "error": error, "active": "",
            "machines": machine_nav(), "healthy": jobs_healthy(),
        }, status_code=status_code)

    @app.get("/login", response_class=HTMLResponse)
    async def login_view(request: Request):
        if session_user(request):
            return RedirectResponse("/settings", status_code=303)
        return login_page(request)

    @app.post("/login")
    async def login(request: Request):
        form = dict(parse_qsl((await request.body()).decode("utf-8", "replace")))
        username = form.get("username", "").strip()
        password = form.get("password", "")
        if not has_account():
            if not username or not password:
                return login_page(request, "Pick a username and a password.", 400)
            with lock:
                db.execute(
                    "INSERT INTO users (username, password_hash) VALUES (?, ?)",
                    (username, hash_password(password)),
                )
                db.commit()
            return start_session(username)
        with lock:
            row = db.execute(
                "SELECT password_hash FROM users WHERE username = ?", (username,)
            ).fetchone()
        if row and verify_password(password, row[0]):
            return start_session(username)
        return login_page(request, "Wrong username or password.", 401)

    @app.get("/logout")
    async def logout(request: Request):
        token = request.cookies.get(SESSION_COOKIE)
        if token:
            with lock:
                db.execute("DELETE FROM sessions WHERE token = ?", (token,))
                db.commit()
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    def latest_rows() -> list[tuple]:
        with lock:
            rows = db.execute(
                "SELECT machine, job, operation, result, duration, uploaded,"
                " examined, message, received_at, versions, details FROM reports ORDER BY id DESC"
            ).fetchall()
        seen, out = set(), []
        for row in rows:
            key = (row[0], row[1])
            if key not in seen:
                seen.add(key)
                out.append(row)
        return out

    def _parse_interval(value: str) -> float:
        """Convert stored interval string (e.g., '1_months', '7_days') to hours."""
        if not value:
            return 0.0
        parts = value.split("_", 1)
        try:
            num = float(parts[0])
        except ValueError:
            return 0.0
        unit = parts[1] if len(parts) > 1 else "hours"
        mult = {"hours": 1, "days": 24, "weeks": 168, "months": 720}.get(unit, 1)
        return num * mult


    def job_interval_map() -> dict[tuple[str, str], float]:
        """(machine, job) -> expected hours between backups; empty means use global STALE_HOURS."""
        with lock:
            rows = db.execute("SELECT machine, job, hours FROM job_intervals").fetchall()
        return {(m, j): _parse_interval(h) for m, j, h in rows if _parse_interval(h) > 0}


    def job_interval_raw_map() -> dict[tuple[str, str], str]:
        """(machine, job) -> raw stored string (e.g., '1_months') for template unit selector."""
        with lock:
            rows = db.execute("SELECT machine, job, hours FROM job_intervals").fetchall()
        return {(m, j): h for m, j, h in rows if h}

    def grace_hours(limit_hours: float) -> float:
        """Slack after the limit: minutes when schedules are tight, hours otherwise."""
        key, default = (
            ("STALE_GRACE_MINUTES", "15") if limit_hours < 24 else ("STALE_GRACE_HOURS", "1")
        )
        try:
            value = float(config.get(key, default) or default)
        except ValueError:
            value = float(default)
        return max(0.0, value / 60 if key == "STALE_GRACE_MINUTES" else value)

    def job_limit(machine, job) -> tuple[float, float, str]:
        """(hours between successes, grace hours, where the limit comes from)."""
        hours = job_interval_map().get((machine, job))
        if hours:
            source = "per-job frequency"
        else:
            try:
                hours = float(config.get("STALE_HOURS", "24") or "24")
            except ValueError:
                hours = 24.0
            source = "global limit"
        return hours, grace_hours(hours), source

    def attention_reason(row: tuple) -> str:
        """Why a latest_rows row is flagged and what clears it; "" when it isn't."""
        machine, job, result, received_at = row[0], row[1], row[3], row[8]
        if result != "Success":
            return (
                f"The latest report is {result or 'Unknown'}, not Success. Fix the cause"
                " (see this job's messages or Duplicati's log); the next successful run clears this."
            )
        hours, grace, source = job_limit(machine, job)
        if received_at >= time.time() - (hours + grace) * 3600:
            return ""
        every = f"{hours / 24:g} days" if hours >= 48 and hours % 24 == 0 else f"{hours:g} hours"
        grace_text = (
            f"{grace * 60:g} min" if grace < 1
            else "1 hour" if grace == 1 else f"{grace:g} hours"
        )
        return (
            f"Last success was {_ago(time.time() - received_at)}, but one is expected every"
            f" {every} ({source}, +{grace_text} grace). Check that Duplicati ran and can reach"
            " the collector. If this job runs less often, set a longer frequency in Settings."
        )

    def is_stale(row: tuple) -> bool:
        return bool(attention_reason(row))

    def stale_jobs() -> list[tuple]:
        return [row for row in latest_rows() if is_stale(row)]

    def streak_map(limit: int = 20, scan: int = 2000) -> dict:
        """Recent results per (machine, job), oldest->newest, for the history bars."""
        with lock:
            rows = db.execute(
                "SELECT machine, job, result FROM reports ORDER BY id DESC LIMIT ?", (scan,)
            ).fetchall()
        out: dict[tuple, list] = {}
        for m, j, r in rows:
            lst = out.setdefault((m, j), [])
            if len(lst) < limit:
                lst.append(r or "Unknown")
        for lst in out.values():
            lst.reverse()
        return out

    def url_map() -> dict[str, str]:
        """Machine -> web UI URL: DB overrides the DUPLICATI_URLS env default."""
        urls = _env_machine_urls()
        with lock:
            rows = db.execute("SELECT machine, url FROM machine_urls").fetchall()
        urls.update({m: u for m, u in rows if u})
        return urls

    def machine_nav() -> list[dict]:
        urls = url_map()
        with lock:
            names = [r[0] for r in db.execute(
                "SELECT DISTINCT machine FROM reports WHERE machine IS NOT NULL ORDER BY machine"
            ).fetchall()]
        return [{"name": n, "slug": _slug(n), "url": urls.get(n)} for n in names]

    def jobs_healthy() -> bool:
        return all(not is_stale(row) for row in latest_rows())

    @app.post("/report")
    async def report(request: Request, token: str | None = Query(None)):
        check_token(token)
        body = await request.body()
        fields = parse_payload(request.headers.get("content-type", ""), body)
        with lock:
            db.execute(
                "INSERT INTO reports (received_at, machine, job, operation, result,"
                " duration, uploaded, examined, versions, message, details, raw)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    time.time(),
                    fields["machine"], fields["job"], fields["operation"], fields["result"],
                    str(fields["duration"] or ""), str(fields["uploaded"] or ""),
                    str(fields["examined"] or ""), str(fields["versions"] or ""),
                    str(fields["message"] or ""), str(fields["details"] or ""),
                    body.decode("utf-8", "replace"),
                ),
            )
            db.commit()
        alerts.alert_report(fields)
        return {"ok": True}

    @app.post("/live")
    async def live_status(request: Request, token: str | None = Query(None)):
        check_token(token)
        body = await request.body()
        fields = parse_payload(request.headers.get("content-type", ""), body)
        with lock:
            live[(fields["machine"], fields["job"])] = (time.time(), fields)
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        now = time.time()
        with lock:
            for key, (ts, _) in list(live.items()):
                if now - ts > LIVE_TTL_SECONDS:
                    del live[key]
            live_snapshot = dict(live)
        streaks = streak_map()
        rows = []
        for machine, job, operation, result, duration, uploaded, examined, message, received_at, versions, details in latest_rows():
            reason = attention_reason((machine, job, operation, result, duration, uploaded, examined, message, received_at, versions, details))
            rows.append({
                "machine": machine or "?",
                "job": job or "?",
                "operation": operation or "",
                "result": result or "Unknown",
                "stale": bool(reason),
                "reason": reason,
                "duration": duration,
                "uploaded": uploaded,
                "examined": examined,
                "versions": versions or "",
                "details": details or "",
                "message": message or "",
                "received_at": received_at,
                "streak": streaks.get((machine, job), []),
                "live": live_snapshot.get((machine, job)),
            })
        known = {(r["machine"], r["job"]) for r in rows}
        for (machine, job), (ts, fields) in live_snapshot.items():
            if not machine or not job:
                continue  # unidentifiable live poke; don't invent a "?" row
            if (machine or "?", job or "?") not in known:
                rows.append({
                    "machine": machine or "?", "job": job or "?",
                    "operation": fields["operation"] or "", "result": "Running", "stale": False,
                    "duration": "", "uploaded": "", "examined": "", "versions": "",
                    "details": "", "message": "",
                    "received_at": ts, "live": (ts, fields),
                    "streak": streaks.get((machine, job), []),
                })
        groups = _group_by_machine(rows, url_map())
        all_rows = [r for g in groups for r in g["rows"]]
        kpi = {
            "machines": len(groups),
            "jobs": len(all_rows),
            "attention": sum(1 for r in all_rows if r["stale"]),
            "last_seen": _ago(now - max((r["received_at"] for r in all_rows), default=now))
            if all_rows else "—",
        }
        return templates.TemplateResponse(request, "index.html", {
            "groups": groups, "now": now, "kpi": kpi,
            "active": "dashboard", "machines": machine_nav(), "healthy": jobs_healthy(),
        })

    @app.get("/job", response_class=HTMLResponse)
    async def job_history(request: Request, machine: str = "", job: str = ""):
        with lock:
            rows = db.execute(
                "SELECT received_at, operation, result, duration, uploaded, examined, message, details"
                " FROM reports WHERE machine IS ? AND job IS ? ORDER BY id DESC LIMIT 100",
                (machine or None, job or None),
            ).fetchall()
        return templates.TemplateResponse(request, "history.html", {
            "machine": machine, "job": job, "rows": rows, "now": time.time(),
            "active": "dashboard", "machines": machine_nav(), "healthy": jobs_healthy(),
        })

    def watch_stale(alerted: set) -> None:
        interval = float(os.environ.get("STALE_CHECK_SECONDS", "300"))
        while True:
            time.sleep(interval)
            stale = {  # (machine, job) -> row
                (row[0], row[1]): row
                for row in stale_jobs()
            }
            for key, row in stale.items():
                if key not in alerted:
                    alerted.add(key)
                    machine, job = row[0], row[1]
                    hours, _grace, source = job_limit(machine, job)
                    alerts.notify(*alerts.format_stale(
                        machine, job, row[3], _ago(time.time() - row[8]), hours, source
                    ))
            alerted.intersection_update(stale)

    threading.Thread(target=watch_stale, args=(set(),), daemon=True).start()

    @app.get("/health")
    async def health():
        ok = all(not is_stale(row) for row in latest_rows())
        return JSONResponse({"status": "ok" if ok else "stale"}, status_code=200 if ok else 503)

    # Weekly digest
    def _digest_mode() -> str:
        return (config.get("WEEKLY_DIGEST", "off") or "off").lower()

    def _digest_day() -> int:
        try:
            return int(config.get("WEEKLY_DIGEST_DAY", "0") or "0")
        except ValueError:
            return 0  # Monday

    def _reports_since(cutoff_ts: float) -> list[tuple]:
        with lock:
            return db.execute(
                "SELECT machine, job, operation, result, duration, uploaded, examined, message, received_at"
                " FROM reports WHERE received_at >= ? ORDER BY received_at DESC",
                (cutoff_ts,),
            ).fetchall()

    def _build_digest(weeks_back: int = 1) -> dict:
        now = time.time()
        cutoff = now - weeks_back * 7 * 86400
        rows = _reports_since(cutoff)
        by_machine_job: dict[tuple[str, str], list[dict]] = {}
        for m, j, op, res, dur, up, ex, msg, ts in rows:
            key = (m or "?", j or "?")
            by_machine_job.setdefault(key, []).append({
                "operation": op or "",
                "result": res or "Unknown",
                "duration": dur or "",
                "uploaded": up or "",
                "examined": ex or "",
                "message": msg or "",
                "received_at": ts,
            })
        summary = []
        for (machine, job), runs in by_machine_job.items():
            latest = runs[0]
            success_count = sum(1 for r in runs if r["result"] == "Success")
            error_count = sum(1 for r in runs if r["result"] in ("Error", "Fatal"))
            warning_count = sum(1 for r in runs if r["result"] == "Warning")
            summary.append({
                "machine": machine,
                "job": job,
                "last_result": latest["result"],
                "last_time": latest["received_at"],
                "runs": len(runs),
                "success": success_count,
                "error": error_count,
                "warning": warning_count,
            })
        return {
            "generated_at": now,
            "period_days": weeks_back * 7,
            "summary": summary,
        }

    def _send_digest(mode: str, force_email: bool = False) -> tuple[str, bool, bool]:
        digest = _build_digest(weeks_back=1)
        text, html = alerts.format_digest(digest)
        push_ok = alerts.notify(
            "Duplicati weekly digest", text, html=alerts.format_digest_telegram(digest)
        )
        email = force_email or mode == "dashboard+email"
        smtp_ok = (
            alerts.smtp_send("Duplicati weekly digest", text, html)
            if email else False
        )
        return text, push_ok, smtp_ok

    def watch_weekly_digest() -> None:
        mode = _digest_mode()
        if mode == "off":
            return
        target_day = _digest_day()  # 0=Mon ... 6=Sun
        interval = 3600  # check hourly
        last_sent_week = -1
        while True:
            time.sleep(interval)
            dt = datetime.fromtimestamp(time.time())
            # Check if it's the right day (0=Mon) and after 06:00
            if dt.weekday() == target_day and dt.hour >= 6:
                # Use ISO week number to avoid double-sending
                iso_week = dt.isocalendar()[1]
                if iso_week != last_sent_week:
                    _send_digest(mode)
                    last_sent_week = iso_week

    threading.Thread(target=watch_weekly_digest, daemon=True).start()

    @app.get("/digest", response_class=HTMLResponse)
    async def digest_view(request: Request):
        digest = _build_digest(weeks_back=1)
        return templates.TemplateResponse(request, "digest.html", {
            "digest": digest, "now": time.time(), "disabled": _digest_mode() == "off",
            "active": "digest", "machines": machine_nav(), "healthy": jobs_healthy(),
        })

    @app.post("/digest/run")
    async def digest_run(token: str | None = Query(None)):
        """Force a digest now (build + push + email) regardless of schedule/mode."""
        check_token(token)
        text, push_ok, smtp_ok = _send_digest(_digest_mode(), force_email=True)
        return {"ok": True, "push": push_ok, "smtp": smtp_ok, "text": text}

    # Alert settings (saved to SQLite, override env)
    def _base_ctx(active: str) -> dict:
        return {"active": active, "machines": machine_nav(), "healthy": jobs_healthy()}

    def _settings_ctx(test_result: str = "",
                      values: dict | None = None, alert_source: str | None = None) -> dict:
        # Use grouped machines (with job rows) like the dashboard for the backup frequency section
        groups = _group_by_machine(
            [{
                "machine": m, "job": j, "operation": o, "result": r, "stale": False,
                "duration": d, "uploaded": up, "examined": ex, "versions": v,
                "details": det, "received_at": ts, "streak": [], "live": None
            } for m, j, o, r, d, up, ex, msg, ts, v, det in latest_rows()],
            url_map()
        )
        if values is None:
            values = {k: config.get(k) for k in _UI_SETTINGS}
        if alert_source is None:
            alert_source = config.get("ALERT_RESULTS", "Error,Fatal")
        return {
            "active": "settings", "machines": groups, "healthy": jobs_healthy(),
            "now": time.time(), "test_result": test_result, "values": values,
            "result_types": list(_RESULT_TYPES),
            "alert_results": [r.strip() for r in alert_source.split(",") if r.strip()],
            "job_intervals": job_interval_map(),         # parsed hours for stale logic
            "job_intervals_raw": job_interval_raw_map(),  # raw strings for template
        }

    def require_session(request: Request) -> RedirectResponse | None:
        return None if session_user(request) else RedirectResponse("/login", status_code=303)

    _PW_MESSAGES = {
        "changed": ("Password updated. Other devices were signed out.", True),
        "current": ("Current password is wrong; nothing changed.", False),
        "empty": ("New password is empty; nothing changed.", False),
    }

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request, test: str = "", pw: str = ""):
        if redirect := require_session(request):
            return redirect
        ctx = _settings_ctx(test_result=test)
        if pw in _PW_MESSAGES:
            ctx["pw_message"], ctx["pw_ok"] = _PW_MESSAGES[pw]
        return templates.TemplateResponse(request, "settings.html", ctx)

    @app.post("/settings/test")
    async def settings_test(request: Request):
        """Send a test on one channel using the values currently in the form (even
        unsaved), then re-render the page with those values kept and the result."""
        if redirect := require_session(request):
            return redirect
        body = await request.body()
        pairs = parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True)
        channel = next((v for k, v in pairs if k == "channel"), "")
        posted = {k: "" for k in _UI_SETTINGS}
        posted["ALERT_RESULTS"] = ",".join(v for k, v in pairs if k == "ALERT_RESULTS")
        for k, v in pairs:
            if k in _UI_SETTINGS and k != "ALERT_RESULTS":
                posted[k] = v
        previous = config.snapshot()
        config.set_values(posted)  # test what's typed; restored below, not persisted
        try:
            ok = False
            if channel == "gotify":
                ok = alerts.gotify("duplicati-collector test", "Gotify test notification")
            elif channel == "telegram":
                ok = alerts.telegram("duplicati-collector test\nTelegram test notification")
            elif channel == "smtp":
                ok = alerts.smtp_send("duplicati-collector test", "Email (SMTP) test notification")
        finally:
            config.restore(previous)
        result = f"{channel}:{'ok' if ok else 'fail'}"
        return templates.TemplateResponse(
            request, "settings.html",
            _settings_ctx(result, posted, posted.get("ALERT_RESULTS", "")),
        )

    @app.post("/settings/password")
    async def settings_password(request: Request):
        user = session_user(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        body = await request.body()
        form = dict(parse_qsl(body.decode("utf-8", "replace")))
        current, new = form.get("current_password", ""), form.get("new_password", "")
        with lock:
            row = db.execute(
                "SELECT password_hash FROM users WHERE username = ?", (user,)
            ).fetchone()
        if not row or not verify_password(current, row[0]):
            return RedirectResponse("/settings?pw=current", status_code=303)
        if not new:
            return RedirectResponse("/settings?pw=empty", status_code=303)
        with lock:
            db.execute(
                "UPDATE users SET password_hash = ? WHERE username = ?",
                (hash_password(new), user),
            )
            db.execute("DELETE FROM sessions")  # sign every device out; re-issue this one
            db.commit()
        return start_session(user, "/settings?pw=changed")

    @app.post("/settings")
    async def settings_save(request: Request):
        if redirect := require_session(request):
            return redirect
        body = await request.body()
        pairs = parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True)
        values = {k: "" for k in _UI_SETTINGS}
        # ALERT_RESULTS is a multi-select: repeated form fields, stored comma-joined.
        values["ALERT_RESULTS"] = ",".join(v for k, v in pairs if k == "ALERT_RESULTS")
        for k, v in pairs:
            if k in _UI_SETTINGS and k != "ALERT_RESULTS":
                values[k] = v
        machine_urls = {
            k[len("murl:"):]: v.strip() for k, v in pairs if k.startswith("murl:")
        }
        job_intervals = {}
        job_units = {}
        cleared = []
        for k, v in pairs:
            if k.startswith("jint:"):
                _, machine, job = k.split(":", 2)
                if not v.strip():
                    cleared.append((machine, job))
                try:
                    h = float(v)
                    if h > 0:
                        job_intervals[(machine, job)] = h
                except ValueError:
                    pass
            elif k.startswith("jint_unit:"):
                _, machine, job = k.split(":", 2)
                if v in ("hours", "days", "weeks", "months"):
                    job_units[(machine, job)] = v
        # Combine value + unit for storage
        stored = {}
        for (machine, job), hours in job_intervals.items():
            unit = job_units.get((machine, job), "hours")
            stored[(machine, job)] = f"{hours}_{unit}"
        with lock:
            for key, value in values.items():
                if value:  # blank => no override, fall back to env/default
                    db.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?)"
                        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, value),
                    )
                else:
                    db.execute("DELETE FROM settings WHERE key = ?", (key,))
            for machine, url in machine_urls.items():
                if url:
                    db.execute(
                        "INSERT INTO machine_urls (machine, url) VALUES (?, ?)"
                        " ON CONFLICT(machine) DO UPDATE SET url = excluded.url",
                        (machine, url),
                    )
                else:
                    db.execute("DELETE FROM machine_urls WHERE machine = ?", (machine,))
            db.executemany("DELETE FROM job_intervals WHERE machine = ? AND job = ?", cleared)
            for (machine, job), val in stored.items():
                db.execute(
                    "INSERT INTO job_intervals (machine, job, hours) VALUES (?, ?, ?)"
                    " ON CONFLICT(machine, job) DO UPDATE SET hours = excluded.hours",
                    (machine, job, val),
                )
            db.commit()
            config.load(dict(db.execute("SELECT key, value FROM settings").fetchall()))
        return RedirectResponse(url="/settings", status_code=303)

    return app


app = create_app()
