"""Alerting: Gotify + Telegram push, SMTP email, and the weekly digest.

All configuration is read through `config.get`, so values saved on the Settings
page (SQLite) take precedence over environment variables.
"""

import json
import smtplib
import ssl
import urllib.request
from email.message import EmailMessage

from . import config


def _alert_results() -> set[str]:
    return {r.strip() for r in config.get("ALERT_RESULTS", "Error,Fatal").split(",") if r.strip()}


def _smtp_config() -> dict | None:
    host = config.get("SMTP_HOST")
    if not host:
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
            return resp.status == 200
    except OSError:
        return False


def telegram(text: str) -> bool:
    """POST to the Telegram Bot API; returns False when not configured or on error."""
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
            return resp.status == 200
    except OSError:
        return False


def notify(title: str, message: str, priority: int = 8) -> bool:
    """Send to every configured push channel (Gotify + Telegram); True if any worked."""
    return gotify(title, message, priority) or telegram(f"{title}\n{message}")


def smtp_send(subject: str, body: str, html: str | None = None) -> bool:
    """Send email via SMTP; returns False when not configured or on error."""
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
    except OSError:
        return False


def alert_failed_report(fields: dict) -> bool:
    """Alert when a completion report's result is in ALERT_RESULTS (default Error,Fatal)."""
    if fields.get("result") not in _alert_results():
        return False
    title = f"Duplicati {fields.get('result')}: {fields.get('machine')}/{fields.get('job')}"
    return notify(title, str(fields.get("message") or fields.get("operation") or "")[:500])
