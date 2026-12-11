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
from pathlib import Path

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


def telegram(text: str, parse_mode: str | None = None) -> bool:
    """POST to the Telegram Bot API; returns False when not configured or on error."""
    if not _channel_enabled("TELEGRAM_ENABLED"):
        return False
    token = config.get("TELEGRAM_BOT_TOKEN")
    chat_id = config.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return False
    payload = {"chat_id": chat_id, "text": text[:4096], "disable_web_page_preview": True}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    body = json.dumps(payload).encode()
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


def notify(title: str, message: str, priority: int = 8, html: str | None = None) -> bool:
    """Send to Gotify (plain text) and Telegram; True if any worked."""
    g = gotify(title, message, priority)
    t = telegram(html or f"{title}\n\n{message}", "HTML" if html else None)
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
        if _LOGO.is_file():
            msg.get_payload()[1].add_related(
                _LOGO.read_bytes(),
                maintype="image",
                subtype="png",
                cid="<logo>",
                filename="logo.png",
                disposition="inline",
            )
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
_ACCENTS = {"Success": "#1a7f4b", "Warning": "#b45309", "Error": "#b42318", "Fatal": "#7f1d1d"}
_MAX_PROBLEMS = 5
_LOGO = Path(__file__).parent / "static" / "icon.png"


def _icon(result) -> str:
    return _ICONS.get(result, "ℹ️")


def _html_page(title: str, content: str, accent: str = "#336697") -> str:
    """Self-contained email: inline styles and tables only, logo attached as cid:logo."""
    return (
        '<!doctype html><html><body style="margin:0;padding:24px 12px;background:#eef2f7;'
        "font-family:-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#1b2430;\">"
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
        '<td align="center"><table role="presentation" width="600" cellpadding="0" cellspacing="0" '
        'style="width:100%;max-width:600px;background:#ffffff;border:1px solid #dfe5ee;'
        'border-radius:14px;border-collapse:separate;">'
        '<tr><td style="padding:18px 26px;border-bottom:1px solid #eef2f7;">'
        '<img src="cid:logo" width="26" height="26" alt="" '
        'style="vertical-align:middle;margin-right:10px;border-radius:6px;">'
        '<span style="font-size:15px;font-weight:600;color:#336697;vertical-align:middle;">'
        "duplicati-collector</span></td></tr>"
        f'<tr><td style="padding:26px;">'
        f'<div style="font-size:20px;font-weight:600;line-height:1.35;">{escape(title)}</div>'
        f'<div style="width:46px;height:4px;background:{accent};border-radius:2px;'
        'margin:14px 0 22px;"></div>'
        f"{content}</td></tr>"
        '<tr><td style="padding:14px 26px;border-top:1px solid #eef2f7;font-size:12px;'
        'color:#8792a6;">Automated message from duplicati-collector</td></tr>'
        "</table></td></tr></table></body></html>"
    )


def _html_table(rows: list[list], header: list[str] | None = None) -> str:
    """Header rows become a full report table; without one, two-column label/value facts."""
    if header:
        cell = (
            "padding:9px 10px 9px 0;border-bottom:1px solid #eef2f7;"
            "font-size:13px;vertical-align:top;"
        )
        head = "".join(
            '<th style="padding:0 10px 9px 0;text-align:left;font-size:11px;'
            "letter-spacing:.07em;text-transform:uppercase;color:#8792a6;"
            'border-bottom:1px solid #dfe5ee;">' + escape(str(h)) + "</th>"
            for h in header
        )
        body = "".join(
            "<tr>"
            + "".join(
                # status and timestamp columns must not wrap
                f'<td style="{cell}{"white-space:nowrap;" if i >= len(row) - 2 else ""}">'
                f"{escape(str(v))}</td>"
                for i, v in enumerate(row)
            )
            + "</tr>"
            for row in rows
        )
    else:
        cell = (
            "padding:9px 14px 9px 0;border-bottom:1px solid #eef2f7;"
            "font-size:14px;vertical-align:top;"
        )
        head = ""
        body = "".join(
            f'<tr><td style="{cell}color:#68758a;width:34%;">{escape(str(row[0]))}</td>'
            f'<td style="{cell}font-weight:600;">{escape(str(row[1]))}</td></tr>'
            for row in rows
        )
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" '
        'style="width:100%;border-collapse:collapse;">'
        + (f"<tr>{head}</tr>" if header else "")
        + body
        + "</table>"
    )


def _report_parts(fields: dict) -> tuple[list[tuple[str, str]], list[str]]:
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
    return facts, problems


def _tg(lines: list[str]) -> str:
    """Join Telegram HTML lines, dropping trailing ones to stay under the 4096 limit."""
    out, size = [], 0
    for line in lines:
        if size + len(line) + 1 > 4000:
            out.append("…")
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)


def format_report_telegram(fields: dict) -> str:
    """Telegram HTML for one backup report."""
    result = fields.get("result")
    facts, problems = _report_parts(fields)
    lines = [
        (f"{_icon(result)} <b>Duplicati {escape(str(result))}: "
         f"{escape(str(fields.get('machine')))}/{escape(str(fields.get('job')))}</b>")
    ]
    if facts:
        lines += ["", *(f"{escape(label)}: <b>{escape(value)}</b>" for label, value in facts)]
    if problems:
        lines += ["", "<b>Details</b>", *(f"• {escape(p)}" for p in problems)]
    return _tg(lines)


def format_report(fields: dict) -> tuple[str, str, str]:
    """(title, plain text, HTML) for one backup report."""
    result = fields.get("result")
    machine, job = fields.get("machine"), fields.get("job")
    title = f"{_icon(result)} Duplicati {result}: {machine}/{job}"
    facts, problems = _report_parts(fields)

    blocks = []
    if facts:
        blocks.append("\n".join(f"{label}: {value}" for label, value in facts))
    if problems:
        blocks.append("Details:\n" + "\n".join(f"• {p}" for p in problems))
    accent = _ACCENTS.get(result, "#336697")
    content = _html_table([list(f) for f in facts]) if facts else ""
    if problems:
        items = "".join(f'<li style="margin:0 0 4px;">{escape(p)}</li>' for p in problems)
        content += (
            '<div style="margin-top:22px;padding:14px 18px;background:#fbfcfe;'
            f"border:1px solid #e3e9f2;border-left:4px solid {accent};"
            'border-radius:8px;"><div style="font-size:11px;font-weight:600;'
            'letter-spacing:.07em;text-transform:uppercase;color:#8792a6;">Details</div>'
            '<ul style="margin:8px 0 0;padding-left:18px;font-size:13px;line-height:1.6;'
            f'color:#334155;">{items}</ul></div>'
        )
    return title, "\n\n".join(blocks), _html_page(title, content, accent)


def format_stale(machine, job, result, last_seen: str, hours: float, source: str) -> tuple[str, str]:
    return (
        f"⏰ Duplicati stale: {machine}/{job}",
        (
            f"Last report: {result or 'Unknown'}, {last_seen}\n"
            f"Expected: a Success every {hours:g}h ({source})"
        ),
    )


def _digest_parts(digest: dict) -> tuple[list[dict], str]:
    jobs = sorted(
        digest["summary"],
        key=lambda s: (-s["error"], -s["warning"], str(s["machine"]), str(s["job"])),
    )
    period = (
        f"Last {digest['period_days']} days, "
        f"generated {datetime.fromtimestamp(digest['generated_at']):%Y-%m-%d %H:%M}"
    )
    return jobs, period


def format_digest_telegram(digest: dict) -> str:
    """Telegram HTML for the weekly digest, jobs with failures first."""
    jobs, period = _digest_parts(digest)
    lines = ["<b>Duplicati weekly digest</b>", escape(period), ""]
    for s in jobs:
        last = f"{datetime.fromtimestamp(s['last_time']):%Y-%m-%d %H:%M}"
        lines += [
            (f"{_icon(s['last_result'])} <b>{escape(str(s['machine']))}/"
             f"{escape(str(s['job']))}</b> — {escape(str(s['last_result']))}"),
            f"Runs: {s['runs']} (ok {s['success']} · warn {s['warning']} · err {s['error']})",
            f"Last: {last}",
        ]
    if not jobs:
        lines.append("No reports received.")
    return _tg(lines)


def format_digest(digest: dict) -> tuple[str, str]:
    """(plain text, HTML) for the weekly digest, jobs with failures first."""
    jobs, period = _digest_parts(digest)
    title = "Duplicati weekly digest"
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
    t = telegram(format_report_telegram(fields), parse_mode="HTML")
    e = smtp_send(title, body, html)
    if g or t or e:
        log.info("alert %s/%s (%s): gotify=%s telegram=%s smtp=%s", machine, job, result, g, t, e)
    else:
        log.warning(
            "alert %s/%s (%s) reached no channel (gotify=%s telegram=%s smtp=%s)",
            machine, job, result, g, t, e,
        )
    return g or t or e
