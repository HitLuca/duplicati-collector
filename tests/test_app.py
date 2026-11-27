import json

import pytest
from fastapi.testclient import TestClient

from app import alerts
from app.main import create_app

FIXTURES = __import__("pathlib").Path(__file__).parent / "fixtures"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REPORT_TOKEN", "secret")
    monkeypatch.setenv("STALE_HOURS", "24")
    return TestClient(create_app())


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
    monkeypatch.setattr(alerts, "telegram", lambda text: sent.append(text) or True)
    assert alerts.notify("title", "body") is True
    assert sent and "title" in sent[0]


def test_settings_requires_token_and_saves(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REPORT_TOKEN", "secret")
    c = TestClient(create_app())

    locked = c.get("/settings")
    assert "Unlock" in locked.text and "GOTIFY_URL" not in locked.text

    resp = c.post("/settings", data={
        "token": "secret",
        "GOTIFY_URL": "http://gotify.lan:2346",
        "TELEGRAM_BOT_TOKEN": "123:abc",
        "ALERT_RESULTS": "Error,Fatal",
    }, follow_redirects=False)
    assert resp.status_code == 303

    page = c.get("/settings?token=secret")
    assert "http://gotify.lan:2346" in page.text
    assert "123:abc" in page.text


def test_machine_url_set_from_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("REPORT_TOKEN", "secret")
    c = TestClient(create_app())
    _post_json(c, "report_success.json")

    dash = c.get("/").text
    assert "Set URL" in dash and "Open Duplicati" not in dash

    resp = c.post("/settings", data={"token": "secret", "murl:nas": "http://nas.lan:8200"},
                  follow_redirects=False)
    assert resp.status_code == 303

    dash = c.get("/").text
    assert 'href="http://nas.lan:8200"' in dash and "Open Duplicati" in dash
