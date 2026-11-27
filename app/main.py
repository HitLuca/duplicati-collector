"""duplicati-collector: receive Duplicati reports, show status, expose health."""

import os
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, quote

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import alerts, config
from .reports import parse_payload

LIVE_TTL_SECONDS = 300

_SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at REAL NOT NULL,
    machine TEXT, job TEXT, operation TEXT, result TEXT,
    duration TEXT, uploaded TEXT, examined TEXT, versions TEXT, message TEXT,
    raw TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS machine_urls (
    machine TEXT PRIMARY KEY,
    url TEXT NOT NULL
);
"""

# Env names that can be set from the Settings page (saved to SQLite, override env).
_UI_SETTINGS = (
    "ALERT_RESULTS", "STALE_HOURS",
    "GOTIFY_URL", "GOTIFY_TOKEN",
    "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
    "SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASS", "SMTP_FROM", "SMTP_TO",
    "WEEKLY_DIGEST", "WEEKLY_DIGEST_DAY",
)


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


def _short_duration(value) -> str:
    """Drop fractional seconds: "00:00:02.6966448" -> "00:00:02"."""
    return re.sub(r"\.\d+$", "", value) if value else ""


def create_app() -> FastAPI:
    data_dir = Path(os.environ.get("DATA_DIR", "./data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(data_dir / "reports.db", check_same_thread=False)
    db.executescript(_SCHEMA)
    if "versions" not in {r[1] for r in db.execute("PRAGMA table_info(reports)")}:
        db.execute("ALTER TABLE reports ADD COLUMN versions TEXT")
    db.commit()
    config.load(dict(db.execute("SELECT key, value FROM settings").fetchall()))
    lock = threading.Lock()
    live = {}  # (machine, job) -> (received_at, parsed fields)
    templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
    templates.env.filters["ago"] = _ago
    templates.env.filters["shortdur"] = _short_duration
    app = FastAPI(title="duplicati-collector")
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")

    def token_valid(token: str | None) -> bool:
        expected = os.environ.get("REPORT_TOKEN")
        return not expected or token == expected

    def check_token(token: str | None) -> None:
        if not token_valid(token):
            raise HTTPException(403, "bad token")

    def latest_rows() -> list[tuple]:
        with lock:
            rows = db.execute(
                "SELECT machine, job, operation, result, duration, uploaded,"
                " examined, message, received_at, versions FROM reports ORDER BY id DESC"
            ).fetchall()
        seen, out = set(), []
        for row in rows:
            key = (row[0], row[1])
            if key not in seen:
                seen.add(key)
                out.append(row)
        return out

    def stale_cutoff() -> float:
        try:
            hours = float(config.get("STALE_HOURS", "24") or "24")
        except ValueError:
            hours = 24.0
        return time.time() - hours * 3600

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
        cutoff = stale_cutoff()
        return all(row[3] == "Success" and row[8] >= cutoff for row in latest_rows())

    @app.post("/report")
    async def report(request: Request, token: str | None = Query(None)):
        check_token(token)
        body = await request.body()
        fields = parse_payload(request.headers.get("content-type", ""), body)
        with lock:
            db.execute(
                "INSERT INTO reports (received_at, machine, job, operation, result,"
                " duration, uploaded, examined, versions, message, raw)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    time.time(),
                    fields["machine"], fields["job"], fields["operation"], fields["result"],
                    str(fields["duration"] or ""), str(fields["uploaded"] or ""),
                    str(fields["examined"] or ""), str(fields["versions"] or ""),
                    str(fields["message"] or ""),
                    body.decode("utf-8", "replace"),
                ),
            )
            db.commit()
        alerts.alert_failed_report(fields)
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
        cutoff = stale_cutoff()
        streaks = streak_map()
        rows = []
        for machine, job, operation, result, duration, uploaded, examined, message, received_at, versions in latest_rows():
            rows.append({
                "machine": machine or "?",
                "job": job or "?",
                "operation": operation or "",
                "result": result or "Unknown",
                "stale": result != "Success" or received_at < cutoff,
                "duration": duration,
                "uploaded": uploaded,
                "examined": examined,
                "versions": versions or "",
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
                "SELECT received_at, operation, result, duration, uploaded, examined, message"
                " FROM reports WHERE machine IS ? AND job IS ? ORDER BY id DESC LIMIT 100",
                (machine or None, job or None),
            ).fetchall()
        return templates.TemplateResponse(request, "history.html", {
            "machine": machine, "job": job, "rows": rows, "now": time.time(),
            "active": "dashboard", "machines": machine_nav(), "healthy": jobs_healthy(),
        })

    def stale_jobs() -> list[tuple]:
        cutoff = stale_cutoff()
        return [row for row in latest_rows() if row[3] != "Success" or row[8] < cutoff]

    def watch_stale(alerted: set) -> None:
        interval = float(os.environ.get("STALE_CHECK_SECONDS", "300"))
        while True:
            time.sleep(interval)
            stale = {  # (machine, job) -> row
                (row[0], row[1]): row
                for row in stale_jobs()
            }
            hours = config.get("STALE_HOURS", "24")
            for key, row in stale.items():
                if key not in alerted:
                    alerted.add(key)
                    alerts.notify(f"Duplicati stale: {row[0]}/{row[1]}",
                                  f"no Success report within {hours}h")
            alerted.intersection_update(stale)

    threading.Thread(target=watch_stale, args=(set(),), daemon=True).start()

    @app.get("/health")
    async def health():
        cutoff = stale_cutoff()
        ok = all(row[3] == "Success" and row[8] >= cutoff for row in latest_rows())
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

    def _format_digest_text(digest: dict) -> str:
        lines = [f"Duplicati weekly digest — {datetime.fromtimestamp(digest['generated_at']):%Y-%m-%d %H:%M}"]
        lines.append(f"Period: last {digest['period_days']} days")
        lines.append("")
        for s in digest["summary"]:
            last = datetime.fromtimestamp(s["last_time"]).strftime("%Y-%m-%d %H:%M")
            lines.append(
                f"{s['machine']}/{s['job']}: {s['runs']} runs "
                f"({s['success']} ok, {s['warning']} warn, {s['error']} err) — "
                f"last: {s['last_result']} at {last}"
            )
        return "\n".join(lines)

    def _format_digest_html(digest: dict) -> str:
        rows = []
        for s in digest["summary"]:
            last = datetime.fromtimestamp(s["last_time"]).strftime("%Y-%m-%d %H:%M")
            rows.append(f"""
                <tr>
                    <td>{s['machine']}</td>
                    <td>{s['job']}</td>
                    <td>{s['runs']}</td>
                    <td>{s['success']}</td>
                    <td>{s['warning']}</td>
                    <td>{s['error']}</td>
                    <td><span class="badge {s['last_result']}">{s['last_result']}</span></td>
                    <td>{last}</td>
                </tr>
            """)
        return f"""
        <html><body style="font-family: system-ui, sans-serif; margin: 2rem;">
            <h2>Duplicati weekly digest</h2>
            <p>Period: last {digest['period_days']} days</p>
            <table style="border-collapse: collapse; width: 100%;">
                <thead>
                    <tr><th>Machine</th><th>Job</th><th>Runs</th><th>Success</th><th>Warning</th><th>Error</th><th>Last result</th><th>Last run</th></tr>
                </thead>
                <tbody>
                    {''.join(rows)}
                </tbody>
            </table>
        </body></html>
        """

    def _send_digest(mode: str, force_email: bool = False) -> tuple[str, bool, bool]:
        digest = _build_digest(weeks_back=1)
        text = _format_digest_text(digest)
        push_ok = alerts.notify("Duplicati weekly digest", text)
        email = force_email or mode == "dashboard+email"
        smtp_ok = (
            alerts.smtp_send("Duplicati weekly digest", text, _format_digest_html(digest))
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

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request, token: str | None = Query(None)):
        unlocked = token_valid(token)
        ctx = _base_ctx("settings") | {
            "unlocked": unlocked, "token": token or "", "now": time.time(),
        }
        if unlocked:
            ctx["values"] = {k: config.get(k) for k in _UI_SETTINGS}
        return templates.TemplateResponse(request, "settings.html", ctx)

    @app.post("/settings")
    async def settings_save(request: Request, token: str | None = Query(None)):
        body = await request.body()
        form = dict(parse_qsl(body.decode("utf-8", "replace")))
        supplied = form.get("token") or token
        check_token(supplied)
        values = {k: form.get(k, "") for k in _UI_SETTINGS}
        machine_urls = {
            k[len("murl:"):]: v.strip()
            for k, v in form.items() if k.startswith("murl:")
        }
        with lock:
            for key, value in values.items():
                db.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?)"
                    " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )
            for machine, url in machine_urls.items():
                if url:
                    db.execute(
                        "INSERT INTO machine_urls (machine, url) VALUES (?, ?)"
                        " ON CONFLICT(machine) DO UPDATE SET url = excluded.url",
                        (machine, url),
                    )
                else:
                    db.execute("DELETE FROM machine_urls WHERE machine = ?", (machine,))
            db.commit()
        config.set_values(values)
        suffix = f"?token={quote(str(supplied))}" if supplied else ""
        return RedirectResponse(url=f"/settings{suffix}", status_code=303)

    return app


app = create_app()
