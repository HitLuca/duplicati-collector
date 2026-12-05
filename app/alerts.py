"""Alerting: Gotify + Telegram push, SMTP email, and the weekly digest.

All configuration is read through `config.get`, so values saved on the Settings
page (SQLite) take precedence over environment variables. Send failures are
logged on the "duplicati-collector" logger.
"""

import json
import logging
import smtplib
import ssl
import urllib.request
from datetime import datetime
from email.message import EmailMessage
from html import escape

from . import config
from .reports import human_size, problem_lines, short_duration

log = logging.getLogger("duplicati-collector")


def _alert_results() -> set[str]:
    return {r.strip() for r in config.get("ALERT_RESULTS", "Error,Fatal").split(",") if r.strip()}


def _channel_enabled(name: str) -> bool:
    """Check if a channel is explicitly enabled (blank env = disabled unless UI saves '1')."""
    val = config.get(name)
    return val is not None and val.strip() == "1"


def _smtp_config() -> dict | None:
    host = config.get("SMTP_HOST")
    if not host or not _channel_enabled("SMTP_ENABLED"):
        return None
    try:
        port = int(config.get("SMTP_PORT", "587") or "587")
    except ValueError:
        port = 587
    return {
        "host": host,
        "port": port,
        "user": config.get("SMTP_USER"),
        "password": config.get("SMTP_PASS"),
        "from": config.get("SMTP_FROM"),
        "to": config.get("SMTP_TO"),
    }


def gotify(title: str, message: str, priority: int = 8) -> bool:
    """POST to Gotify's message API; returns False when not configured or on error."""
    if not _channel_enabled("GOTIFY_ENABLED"):
        return False
    url = config.get("GOTIFY_URL")
    token = config.get("GOTIFY_TOKEN")
    if not url or not token:
        return False
    body = json.dumps({"title": title, "message": message, "priority": priority}).encode()
    req = urllib.request.Request(
        f"{url.rstrip('/')}/message?token={token}",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status == 200:
                return True
            log.warning("gotify HTTP %s for %r", resp.status, title)
            return False
    except OSError as exc:
        log.warning("gotify send to %s failed: %s", url, exc)
        return False


def telegram(text: str) -> bool:
    """POST to the Telegram Bot API; returns False when not configured or on error."""
    if not _channel_enabled("TELEGRAM_ENABLED"):
        return False
    token = config.get("TELEGRAM_BOT_TOKEN")
    chat_id = config.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return False
    body = json.dumps({
        "chat_id": chat_id,
        "text": text[:4096],
        "disable_web_page_preview": True,
    }).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status == 200:
                return True
            log.warning("telegram HTTP %s", resp.status)
            return False
    except OSError as exc:
        log.warning("telegram send failed: %s", exc)
        return False


def notify(title: str, message: str, priority: int = 8) -> bool:
    """Send to every configured push channel (Gotify + Telegram); True if any worked."""
    g = gotify(title, message, priority)
    t = telegram(f"{title}\n\n{message}")
    return g or t


def smtp_send(subject: str, body: str, html: str | None = None) -> bool:
    """Send email via SMTP (STARTTLS); returns False when not configured or on error."""
    cfg = _smtp_config()
    if not cfg or not cfg["from"] or not cfg["to"]:
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg["from"]
    msg["To"] = cfg["to"]
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    context = ssl.create_default_context()
    try:
        with smtplib.SMTP(cfg["host"], cfg["port"], timeout=10) as s:
            s.starttls(context=context)
            if cfg["user"] and cfg["password"]:
                s.login(cfg["user"], cfg["password"])
            s.send_message(msg)
        return True
    except OSError as exc:
        log.warning("smtp send via %s:%s failed: %s", cfg["host"], cfg["port"], exc)
        return False


_ICONS = {"Success": "✅", "Warning": "⚠️", "Error": "❌", "Fatal": "🔥"}
_MAX_PROBLEMS = 5


def _icon(result) -> str:
    return _ICONS.get(result, "ℹ️")


def _html_page(title: str, content: str) -> str:
    return (
        '<html><body style="font-family: system-ui, sans-serif; color: #14161c;">'
        f"<h2>{escape(title)}</h2>{content}</body></html>"
    )


def _html_table(rows: list[list], header: list[str] | None = None) -> str:
    cell = 'style="padding: 4px 12px 4px 0; text-align: left; vertical-align: top;"'
    head = "".join(f"<th {cell}>{escape(h)}</th>" for h in header or [])
    body = "".join(
        "<tr>" + "".join(f"<td {cell}>{escape(str(v))}</td>" for v in row) + "</tr>"
        for row in rows
    )
    return f'<table style="border-collapse: collapse;"><tr>{head}</tr>{body}</table>'


def format_report(fields: dict) -> tuple[str, str, str]:
    """(title, plain text, HTML) for one backup report."""
    result = fields.get("result")
    machine, job = fields.get("machine"), fields.get("job")
    title = f"{_icon(result)} Duplicati {result}: {machine}/{job}"
    facts = [
        (label, str(value))
        for label, value in (
            ("Operation", fields.get("operation")),
            ("Duration", short_duration(fields.get("duration"))),
            ("Uploaded", human_size(fields.get("uploaded"))),
            ("Examined", human_size(fields.get("examined"))),
            ("Versions", fields.get("versions")),
        )
        if value not in (None, "")
    ]
    problems = problem_lines(fields.get("details"), fields.get("message"))
    hidden = len(problems) - _MAX_PROBLEMS
    problems = [p if len(p) <= 300 else p[:299] + "…" for p in problems[:_MAX_PROBLEMS]]
    if hidden > 0:
        problems.append(f"…and {hidden} more (see the dashboard)")

    blocks = []
    if facts:
        blocks.append("\n".join(f"{label}: {value}" for label, value in facts))
    if problems:
        blocks.append("Details:\n" + "\n".join(f"• {p}" for p in problems))
    content = _html_table([list(f) for f in facts]) if facts else ""
    if problems:
        items = "".join(f"<li>{escape(p)}</li>" for p in problems)
        content += f"<h3>Details</h3><ul>{items}</ul>"
    return title, "\n\n".join(blocks), _html_page(title, content)


def format_stale(machine, job, result, last_seen: str, hours: float, source: str) -> tuple[str, str]:
    return (
        f"⏰ Duplicati stale: {machine}/{job}",
        (
            f"Last report: {result or 'Unknown'}, {last_seen}\n"
            f"Expected: a Success every {hours:g}h ({source})"
        ),
    )


def format_digest(digest: dict) -> tuple[str, str]:
    """(plain text, HTML) for the weekly digest, jobs with failures first."""
    jobs = sorted(
        digest["summary"],
        key=lambda s: (-s["error"], -s["warning"], str(s["machine"]), str(s["job"])),
    )
    title = "Duplicati weekly digest"
    period = (
        f"Last {digest['period_days']} days, "
        f"generated {datetime.fromtimestamp(digest['generated_at']):%Y-%m-%d %H:%M}"
    )
    blocks, rows = [period], []
    for s in jobs:
        last = f"{datetime.fromtimestamp(s['last_time']):%Y-%m-%d %H:%M}"
        status = f"{_icon(s['last_result'])} {s['last_result']}"
        blocks.append(
            f"{_icon(s['last_result'])} {s['machine']}/{s['job']}: {s['last_result']}\n"
            f"Runs: {s['runs']} (ok {s['success']}, warning {s['warning']}, error {s['error']})\n"
            f"Last: {last}"
        )
        rows.append([s["machine"], s["job"], s["runs"], s["success"], s["warning"],
                     s["error"], status, last])
    if not jobs:
        blocks.append("No reports received.")
        content = "<p>No reports received.</p>"
    else:
        content = _html_table(rows, ["Machine", "Job", "Runs", "Success", "Warning", "Error",
                                     "Last result", "Last run"])
    return "\n\n".join(blocks), _html_page(title, f"<p>{escape(period)}</p>{content}")


def alert_report(fields: dict) -> bool:
    """Fire on every backup whose result is in ALERT_RESULTS, on ALL channels
    (Gotify, Telegram, and SMTP email). Include Success in ALERT_RESULTS to
    test every channel on a successful backup."""
    result = fields.get("result")
    if result not in _alert_results():
        return False
    machine, job = fields.get("machine"), fields.get("job")
    title, body, html = format_report(fields)
    g = gotify(title, body)
    t = telegram(f"{title}\n\n{body}")
    e = smtp_send(title, body, html)
    if g or t or e:
        log.info("alert %s/%s (%s): gotify=%s telegram=%s smtp=%s", machine, job, result, g, t, e)
    else:
        log.warning(
            "alert %s/%s (%s) reached no channel (gotify=%s telegram=%s smtp=%s)",
            machine, job, result, g, t, e,
        )
    return g or t or e
