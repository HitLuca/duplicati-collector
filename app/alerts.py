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
from email.message import EmailMessage

from . import config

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
    return gotify(title, message, priority) or telegram(f"{title}\n{message}")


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


def alert_report(fields: dict) -> bool:
    """Fire on every backup whose result is in ALERT_RESULTS, on ALL channels
    (Gotify, Telegram, and SMTP email). Include Success in ALERT_RESULTS to
    test every channel on a successful backup."""
    result = fields.get("result")
    if result not in _alert_results():
        return False
    machine, job = fields.get("machine"), fields.get("job")
    title = f"Duplicati {result}: {machine}/{job}"
    body = str(fields.get("message") or fields.get("operation") or "")[:500]
    details = str(fields.get("details") or "").strip()
    if details:
        body = f"{body}\n{details}"[:600] if body else details[:600]
    g = gotify(title, body)
    t = telegram(f"{title}\n{body}")
    e = smtp_send(title, body)
    if g or t or e:
        log.info("alert %s/%s (%s): gotify=%s telegram=%s smtp=%s", machine, job, result, g, t, e)
    else:
        log.warning(
            "alert %s/%s (%s) reached no channel (gotify=%s telegram=%s smtp=%s)",
            machine, job, result, g, t, e,
        )
    return g or t or e
