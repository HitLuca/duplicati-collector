import json

import pytest
from fastapi.testclient import TestClient

from app import alerts
from app.main import create_app

FIXTURES = __import__("pathlib").Path(__file__).parent / "fixtures"


def _row_html(page: str, job: str) -> str:
    idx = page.index(f'<td><a href="/job?machine=nas&job={job}">')
    return page[page.rfind("<tr", 0, idx):page.find("</tr>", idx) + 5]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REPORT_TOKEN", "secret")
    monkeypatch.setenv("STALE_HOURS", "24")
    return TestClient(create_app())


def _login(c, username="admin", password="hunter2"):
    resp = c.post("/login", data={"username": username, "password": password},
                  follow_redirects=False)
    assert resp.status_code == 303, resp.text
    return resp


def test_app_version_env_overrides_pyproject(monkeypatch):
    from app.main import _app_version

    monkeypatch.setenv("APP_VERSION", "9.9.9")
    assert _app_version() == "9.9.9"


def test_report_requires_token(client):
    body = (FIXTURES / "report_success.json").read_bytes()
    assert client.post("/report", content=body).status_code == 403
    assert client.post("/report?token=wrong", content=body).status_code == 403


def test_report_json_then_dashboard_and_health(client):
    body = (FIXTURES / "report_success.json").read_bytes()
    resp = client.post(
        "/report?token=secret", content=body, headers={"content-type": "application/json"}
    )
    assert resp.status_code == 200 and resp.json() == {"ok": True}

    page = client.get("/")
    assert page.status_code == 200
    assert "nas" in page.text and "photos" in page.text and "Success" in page.text

    assert client.get("/health").status_code == 200


def test_failed_report_flips_health(client):
    body = (FIXTURES / "report_error.form").read_bytes()
    client.post(
        "/report?token=secret",
        content=body,
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert client.get("/health").status_code == 503
    assert "Error" in client.get("/").text


def test_live_endpoint(client):
    payload = b'{"machine-name": "nas", "backup-name": "photos", "parsedresult": "Running"}'
    assert client.post(
        "/live?token=secret", content=payload, headers={"content-type": "application/json"}
    ).json() == {"ok": True}
    assert "live update" in client.get("/").text


def test_unidentified_live_post_adds_no_row(client):
    client.post(
        "/live?token=secret", content=b'{"status": "Progress"}',
        headers={"content-type": "application/json"},
    )
    assert "<td>?</td>" not in client.get("/").text


def test_dashboard_groups_by_machine_and_links_ui(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REPORT_TOKEN", "secret")
    monkeypatch.setenv("DUPLICATI_URLS", "nas=http://nas.lan:8200, rpi=http://rpi.lan:8200")
    c = TestClient(create_app())
    c.post("/report?token=secret", content=(FIXTURES / "report_success.json").read_bytes(),
           headers={"content-type": "application/json"})
    rpi = json.dumps({"extra": {
        "%PARSEDRESULT%": "Success", "%machine-name%": "rpi", "%backup-name%": "docs",
    }}).encode()
    c.post("/report?token=secret", content=rpi, headers={"content-type": "application/json"})

    page = c.get("/").text
    assert "<h2>" in page and page.count("<h2>") == 2  # one group per machine
    assert 'href="http://nas.lan:8200"' in page
    assert 'href="http://rpi.lan:8200"' in page
    assert page.count("Open Duplicati") == 2 and 'target="_blank"' in page


def _post_json(client, fixture):
    body = (FIXTURES / fixture).read_bytes()
    return client.post(
        "/report?token=secret", content=body, headers={"content-type": "application/json"}
    )


def _post_form(client, fixture):
    body = (FIXTURES / fixture).read_bytes()
    return client.post(
        "/report?token=secret", content=body,
        headers={"content-type": "application/x-www-form-urlencoded"},
    )


def test_job_history_page(client):
    _post_json(client, "report_success.json")
    _post_form(client, "report_error.form")
    page = client.get("/job?machine=nas&job=photos")
    assert page.status_code == 200
    assert page.text.count("photos") >= 1
    assert "Success" in page.text and "Error" in page.text
    # dashboard links to the history page
    assert "/job?machine=nas&job=photos" in client.get("/").text


def test_error_details_shown_on_dashboard_and_history(client):
    body = json.dumps({
        "Data": {"ParsedResult": "Error", "MainOperation": "Backup",
                 "Errors": [{"Message": "disk full"}]},
        "Extra": {"machine-name": "nas", "backup-name": "photos"},
    }).encode()
    client.post("/report?token=secret", content=body, headers={"content-type": "application/json"})
    assert "disk full" in client.get("/").text
    assert "disk full" in client.get("/job?machine=nas&job=photos").text


def test_alert_fires_on_error_only(client, monkeypatch):
    sent = []
    monkeypatch.setattr(alerts, "gotify", lambda t, m, priority=8: sent.append(t) or True)
    _post_json(client, "report_success.json")
    assert sent == []
    _post_form(client, "report_error.form")
    assert len(sent) == 1 and "Error" in sent[0] and "nas/photos" in sent[0]


def test_digest_run_forces_send(client, monkeypatch):
    sent = []
    monkeypatch.setattr(alerts, "gotify", lambda t, m, priority=8: sent.append("gotify") or True)
    monkeypatch.setattr(alerts, "smtp_send", lambda s, b, html=None: sent.append("smtp") or True)
    _post_json(client, "report_success.json")
    assert client.post("/digest/run").status_code == 403
    data = client.post("/digest/run?token=secret").json()
    assert data["push"] is True and data["smtp"] is True
    assert "nas/photos" in data["text"]
    assert sent == ["gotify", "smtp"]


def test_notify_falls_back_to_telegram(monkeypatch):
    sent = []
    monkeypatch.setattr(alerts, "gotify", lambda *a, **k: False)
    monkeypatch.setattr(alerts, "telegram",
                        lambda text, parse_mode=None: sent.append(text) or True)
    assert alerts.notify("title", "body") is True
    assert sent and "title" in sent[0]
    assert alerts.notify("title", "plain", html="<b>formatted</b>") is True
    assert sent[-1] == "<b>formatted</b>"


def test_settings_requires_login_and_saves(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REPORT_TOKEN", "secret")
    c = TestClient(create_app())

    locked = c.get("/settings", follow_redirects=False)
    assert locked.status_code == 303 and locked.headers["location"] == "/login"
    assert "Create your account" in c.get("/login").text

    _login(c)  # first visit creates the account

    resp = c.post("/settings", data={
        "GOTIFY_URL": "http://gotify.lan:2346",
        "TELEGRAM_BOT_TOKEN": "123:abc",
        "ALERT_RESULTS": "Error,Fatal",
    }, follow_redirects=False)
    assert resp.status_code == 303

    # The session cookie alone is enough; no token in the URL.
    page = c.get("/settings")
    assert "http://gotify.lan:2346" in page.text
    assert "123:abc" in page.text


def test_password_change_signs_out_other_devices(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    c = TestClient(create_app())
    _login(c)
    other = TestClient(create_app())
    _login(other)

    resp = c.post("/settings/password",
                  data={"current_password": "hunter2", "new_password": "newpass"},
                  follow_redirects=False)
    assert resp.status_code == 303
    assert other.get("/settings", follow_redirects=False).status_code == 303
    assert c.get("/settings").status_code == 200  # this device got a fresh session

    c.get("/logout", follow_redirects=False)
    old = c.post("/login", data={"username": "admin", "password": "hunter2"},
                 follow_redirects=False)
    assert old.status_code == 401
    _login(c, password="newpass")


def test_password_change_rejects_wrong_current(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    c = TestClient(create_app())
    _login(c)

    resp = c.post("/settings/password",
                  data={"current_password": "nope", "new_password": "newpass"},
                  follow_redirects=False)
    assert resp.headers["location"] == "/settings?pw=current"
    assert "Current password is wrong" in c.get("/settings?pw=current").text
    _login(c, password="hunter2")  # unchanged


def test_reset_password_script(tmp_path, monkeypatch):
    from app.reset_password import main

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    c = TestClient(create_app())
    _login(c)

    main(["admin", "-p", "resetpw"])
    assert c.get("/settings", follow_redirects=False).status_code == 303  # signed out
    assert c.post("/login", data={"username": "admin", "password": "hunter2"},
                  follow_redirects=False).status_code == 401
    assert c.post("/login", data={"username": "admin", "password": "resetpw"},
                  follow_redirects=False).status_code == 303


def test_reset_password_script_without_account(tmp_path, monkeypatch):
    from app.reset_password import main

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    with pytest.raises(SystemExit, match="No account yet"):
        main(["admin", "-p", "resetpw"])


def test_login_rejects_wrong_password(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    c = TestClient(create_app())
    _login(c)
    bad = c.post("/login", data={"username": "admin", "password": "nope"},
                 follow_redirects=False)
    assert bad.status_code == 401 and "Wrong username or password" in bad.text

    c.get("/logout", follow_redirects=False)
    assert c.get("/settings", follow_redirects=False).status_code == 303


def test_machine_url_set_from_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REPORT_TOKEN", "secret")
    c = TestClient(create_app())
    _login(c)
    _post_json(c, "report_success.json")

    dash = c.get("/").text
    assert "Set URL" in dash and "Open Duplicati" not in dash

    resp = c.post("/settings", data={"murl:nas": "http://nas.lan:8200"},
                  follow_redirects=False)
    assert resp.status_code == 303

    dash = c.get("/").text
    assert 'href="http://nas.lan:8200"' in dash and "Open Duplicati" in dash


def test_alert_results_multiselect_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REPORT_TOKEN", "secret")
    c = TestClient(create_app())
    _login(c)

    resp = c.post("/settings", data={
        "ALERT_RESULTS": ["Success", "Warning", "Fatal"],
    }, follow_redirects=False)
    assert resp.status_code == 303
    assert alerts.config.get("ALERT_RESULTS") == "Success,Warning,Fatal"

    page = c.get("/settings").text
    for r in ["Success", "Warning", "Fatal"]:
        assert f'value="{r}" checked' in page
    assert 'value="Error" checked' not in page


def test_email_fires_only_on_selected_result(client, monkeypatch):
    emailed = []
    monkeypatch.setattr(alerts, "gotify", lambda *a, **k: False)
    monkeypatch.setattr(alerts, "telegram", lambda *a, **k: False)
    monkeypatch.setattr(alerts, "smtp_send", lambda s, b, html=None: emailed.append(s) or True)

    _post_json(client, "report_success.json")  # Success is not in the default Error,Fatal
    assert emailed == []
    _post_form(client, "report_error.form")     # Error is
    assert len(emailed) == 1 and "Error" in emailed[0]


def test_settings_test_button(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REPORT_TOKEN", "secret")
    c = TestClient(create_app())
    _login(c)
    monkeypatch.setattr(alerts, "smtp_send", lambda *a, **k: True)

    resp = c.post("/settings/test", data={"channel": "smtp"},
                  follow_redirects=False)
    assert resp.status_code == 200
    assert "sent OK" in resp.text


def test_settings_test_uses_typed_values(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REPORT_TOKEN", "secret")
    c = TestClient(create_app())
    _login(c)
    seen = {}
    monkeypatch.setattr(alerts, "telegram",
                        lambda text: seen.setdefault("token", alerts.config.get("TELEGRAM_BOT_TOKEN")) or True)

    c.post("/settings/test", data={"channel": "telegram",
                                   "TELEGRAM_BOT_TOKEN": "typed-not-saved"})
    assert seen["token"] == "typed-not-saved"          # tested the typed value
    assert not alerts.config.get("TELEGRAM_BOT_TOKEN")  # but it was not persisted


def test_login_does_not_wipe_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REPORT_TOKEN", "secret")
    c = TestClient(create_app())
    _login(c)
    c.post("/settings", data={"GOTIFY_URL": "http://saved"}, follow_redirects=False)
    assert alerts.config.get("GOTIFY_URL") == "http://saved"

    _login(c)  # signing in again must not touch saved settings
    assert alerts.config.get("GOTIFY_URL") == "http://saved"
    assert 'value="http://saved"' in c.get("/settings").text


def test_blank_setting_falls_back_to_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REPORT_TOKEN", "secret")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "env-chat")
    c = TestClient(create_app())
    _login(c)
    # env values are shown in the form
    assert 'value="env-token"' in c.get("/settings").text

    # saving with the Telegram fields blank must not shadow .env
    c.post("/settings", data={"GOTIFY_URL": "http://g"},
           follow_redirects=False)
    assert alerts.config.get("TELEGRAM_BOT_TOKEN") == "env-token"
    assert alerts.config.get("TELEGRAM_CHAT_ID") == "env-chat"


def test_legacy_empty_override_is_cleaned(tmp_path, monkeypatch):
    import sqlite3
    from pathlib import Path

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env-token")
    create_app()  # creates the DB
    con = sqlite3.connect(Path(tmp_path) / "reports.db")
    con.execute("INSERT INTO settings (key, value) VALUES ('TELEGRAM_BOT_TOKEN', '')")
    con.commit()
    con.close()

    create_app()  # restart: empty override dropped, env applies
    assert alerts.config.get("TELEGRAM_BOT_TOKEN") == "env-token"


def test_channel_enabled_toggles_respected(monkeypatch):
    """_channel_enabled respects the ENABLED flags."""
    monkeypatch.setenv("GOTIFY_ENABLED", "")
    monkeypatch.setenv("TELEGRAM_ENABLED", "")
    monkeypatch.setenv("SMTP_ENABLED", "")
    assert alerts._channel_enabled("GOTIFY_ENABLED") is False
    assert alerts._channel_enabled("TELEGRAM_ENABLED") is False
    assert alerts._channel_enabled("SMTP_ENABLED") is False

    monkeypatch.setenv("GOTIFY_ENABLED", "1")
    monkeypatch.setenv("SMTP_ENABLED", "1")
    assert alerts._channel_enabled("GOTIFY_ENABLED") is True
    assert alerts._channel_enabled("TELEGRAM_ENABLED") is False
    assert alerts._channel_enabled("SMTP_ENABLED") is True


def test_per_job_stale_interval_overrides_global(tmp_path, monkeypatch):
    """Per-job interval in Settings overrides global STALE_HOURS for stale detection."""
    import sqlite3
    import time

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REPORT_TOKEN", "secret")
    c = TestClient(create_app())
    _login(c)

    c.post("/settings", data={
        "STALE_HOURS": "12",           # global: 12h
        "jint:nas:daily": "24",        # daily job: 24h
        "jint:nas:biweekly": "336",    # biweekly: 336h
    }, follow_redirects=False)

    # Insert reports at different ages
    con = sqlite3.connect(tmp_path / "reports.db")
    now = time.time()
    con.execute("INSERT INTO reports (received_at, machine, job, result, raw) VALUES (?,?,?,?,?)",
                (now - 20*3600, "nas", "daily", "Success", "{}"))     # 20h < 24h -> OK
    con.execute("INSERT INTO reports (received_at, machine, job, result, raw) VALUES (?,?,?,?,?)",
                (now - 30*3600, "nas", "biweekly", "Success", "{}"))  # 30h < 336h -> OK
    con.execute("INSERT INTO reports (received_at, machine, job, result, raw) VALUES (?,?,?,?,?)",
                (now - 15*3600, "nas", "noplain", "Success", "{}"))   # 15h > 12h -> stale
    con.commit()
    con.close()

    resp = c.get("/")
    # Check each job's row for stale class
    for job, should_be_stale in [("daily", False), ("biweekly", False), ("noplain", True)]:
        # Find the <tr> containing this job
        idx = resp.text.index(f'<td><a href="/job?machine=nas&job={job}">')
        row_start = resp.text.rfind("<tr", 0, idx)
        row_end = resp.text.find("</tr>", idx) + 5
        row_html = resp.text[row_start:row_end]
        is_stale = 'class="stale' in row_html
        assert is_stale == should_be_stale, f"{job}: expected stale={should_be_stale}, got {is_stale}"


def test_stale_grace_period(tmp_path, monkeypatch):
    """A report slightly late is not stale: grace is 15m, or 1h at a day or more."""
    import sqlite3
    import time

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REPORT_TOKEN", "secret")
    monkeypatch.setenv("STALE_HOURS", "24")
    c = TestClient(create_app())
    _login(c)

    c.post("/settings", data={
        "jint:nas:hourly": "12",
        "jint:nas:hourly_late": "12",
        "jint:nas:daily": "24",
        "jint:nas:daily_late": "24",
    }, follow_redirects=False)

    con = sqlite3.connect(tmp_path / "reports.db")
    now = time.time()
    for job, age_hours in [
        ("hourly", 12.2), ("hourly_late", 12.4),   # 12h limit: 15m grace
        ("daily", 24.5), ("daily_late", 25.2),     # 24h limit: 1h grace
    ]:
        con.execute("INSERT INTO reports (received_at, machine, job, result, raw) VALUES (?,?,?,?,?)",
                    (now - age_hours*3600, "nas", job, "Success", "{}"))
    con.commit()
    con.close()

    resp = c.get("/")
    for job, should_be_stale in [("hourly", False), ("hourly_late", True),
                                 ("daily", False), ("daily_late", True)]:
        assert ('class="stale' in _row_html(resp.text, job)) == should_be_stale, job


def test_grace_period_settings(tmp_path, monkeypatch):
    """The grace values saved on the Settings page widen the stale cutoff."""
    import sqlite3
    import time

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REPORT_TOKEN", "secret")
    monkeypatch.setenv("STALE_HOURS", "24")
    c = TestClient(create_app())
    _login(c)

    c.post("/settings", data={
        "STALE_GRACE_HOURS": "2",
        "STALE_GRACE_MINUTES": "60",
        "jint:nas:daily": "24",
        "jint:nas:daily_late": "24",
        "jint:nas:hourly": "12",
    }, follow_redirects=False)

    con = sqlite3.connect(tmp_path / "reports.db")
    now = time.time()
    for job, age_hours in [
        ("daily", 25.5), ("daily_late", 26.5),   # 24h limit + 2h grace
        ("hourly", 12.5),                        # 12h limit + 60m grace
    ]:
        con.execute("INSERT INTO reports (received_at, machine, job, result, raw) VALUES (?,?,?,?,?)",
                    (now - age_hours*3600, "nas", job, "Success", "{}"))
    con.commit()
    con.close()

    resp = c.get("/")
    for job, should_be_stale in [("daily", False), ("daily_late", True), ("hourly", False)]:
        assert ('class="stale' in _row_html(resp.text, job)) == should_be_stale, job


def test_report_notification_layout():
    title, text, html = alerts.format_report({
        "machine": "nas", "job": "photos", "result": "Error", "operation": "Backup",
        "duration": "00:01:02.55", "uploaded": 1536, "message": None,
        "details": "\n".join(f"<problem {i}>" for i in range(7)),
    })
    assert title == "❌ Duplicati Error: nas/photos"
    assert "Duration: 00:01:02\nUploaded: 1.5 KB\n\nDetails:\n• <problem 0>" in text
    assert "<problem 5>" not in text and "…and 2 more" in text
    assert "&lt;problem 0&gt;" in html and "<problem 0>" not in html
    assert "cid:logo" in html


def test_digest_layout_puts_failures_first_and_escapes():
    job = {"machine": "<m>", "last_time": 0, "runs": 1, "success": 1, "warning": 0, "error": 0,
           "job": "ok", "last_result": "Success"}
    bad = job | {"job": "bad", "success": 0, "error": 1, "last_result": "Error"}
    text, html = alerts.format_digest({"generated_at": 0, "period_days": 7, "summary": [job, bad]})
    assert text.index("<m>/bad") < text.index("<m>/ok")
    assert "&lt;m&gt;" in html and "<m>" not in html


def test_telegram_report_and_digest_are_html_and_escaped():
    text = alerts.format_report_telegram({
        "machine": "<m>", "job": "photos", "result": "Error", "operation": "Backup",
        "duration": "00:01:02", "details": "<problem>",
    })
    assert text.startswith("❌ <b>Duplicati Error: &lt;m&gt;/photos</b>")
    assert "Operation: <b>Backup</b>" in text and "• &lt;problem&gt;" in text
    assert "<m>" not in text and "<problem>" not in text

    summary = [{"machine": "nas", "job": f"job{i}", "runs": 1, "success": 1, "warning": 0,
                "error": 1 if i == 0 else 0, "last_result": "Error" if i == 0 else "Success",
                "last_time": 0} for i in range(100)]
    text = alerts.format_digest_telegram(
        {"generated_at": 0, "period_days": 7, "summary": summary})
    assert len(text) <= 4096 and "job0" in text and text.endswith("…")


def test_smtp_embeds_logo_inline(monkeypatch):
    sent = {}

    class FakeSMTP:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self, **k):
            pass

        def send_message(self, msg):
            sent["msg"] = msg

    monkeypatch.setenv("SMTP_HOST", "mail.example")
    monkeypatch.setenv("SMTP_FROM", "a@example")
    monkeypatch.setenv("SMTP_TO", "b@example")
    monkeypatch.setattr(alerts, "_channel_enabled", lambda name: True)
    monkeypatch.setattr(alerts.smtplib, "SMTP", FakeSMTP)

    assert alerts.smtp_send("subject", "body", "<p><img src='cid:logo'></p>") is True
    images = [p for p in sent["msg"].walk() if p.get_content_type() == "image/png"]
    assert images and images[0]["Content-ID"] == "<logo>"


def test_notify_sends_to_both_push_channels(monkeypatch):
    sent = []
    monkeypatch.setattr(alerts, "gotify", lambda *a, **k: sent.append("gotify") or True)
    monkeypatch.setattr(alerts, "telegram",
                        lambda text, parse_mode=None: sent.append("telegram") or True)
    assert alerts.notify("title", "body") is True
    assert sent == ["gotify", "telegram"]


def test_blank_job_interval_clears_saved_value(client):
    _login(client)
    _post_json(client, "report_success.json")
    key = "jint:nas:photos"
    client.post("/settings", data={key: "48"})
    assert 'value="48"' in client.get("/settings").text
    client.post("/settings", data={key: ""})
    page = client.get("/settings").text
    field = page[page.index(f'name="{key}"'):]
    assert 'value=""' in field[:field.index(">")]


def test_flagged_job_explains_why(client, tmp_path):
    import sqlite3
    import time

    _post_json(client, "report_success.json")
    assert "Needs attention:" not in client.get("/").text

    con = sqlite3.connect(tmp_path / "reports.db")
    con.execute("UPDATE reports SET received_at = ?", (time.time() - 3 * 86400,))
    con.commit()
    page = client.get("/").text
    assert "Last success was 3 days ago" in page
    assert "every 24 hours (global limit, +1 hour grace)" in page
    assert "/settings#backup-frequency" in page

    con.execute("UPDATE reports SET result = 'Warning'")
    con.commit()
    con.close()
    page = client.get("/").text
    assert "The latest report is Warning, not Success" in page
    assert "/settings#backup-frequency" not in page
