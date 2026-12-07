"""Streamlit UI smoke tests with AppTest. The UI's HTTP calls are routed to the FastAPI TestClient."""
import requests
from pathlib import Path

from streamlit.testing.v1 import AppTest

APP = str(Path(__file__).resolve().parent.parent / "ui" / "app.py")


def _route_to(client, monkeypatch):
    def fake_request(method, url, headers=None, timeout=None, **kw):
        path = url.split("8000", 1)[-1] if "8000" in url else url
        return client.request(method, path, headers=headers or {}, **kw)

    monkeypatch.setattr(requests, "request", fake_request)


def _login(at: AppTest, email: str) -> AppTest:
    at.text_input[0].set_value(email)
    at.text_input[1].set_value("Demo@12345")
    at.button[0].click()
    return at.run(timeout=60)


def test_login_ask_and_pages(client, monkeypatch):
    _route_to(client, monkeypatch)
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception
    at = _login(at, "employee@example.com")
    assert not at.exception
    assert any("Ask a policy question" in h.value for h in at.header)
    at.chat_input[0].set_value("When must travel expense claims be submitted?").run(timeout=120)
    assert not at.exception
    md = " ".join(m.value for m in at.markdown)
    assert "15 days" in md and "Acme Travel Policy v2.0" in md
    assert any("30 days" in w.value for w in at.warning)
    for page in ("Compare", "Documents"):
        at.sidebar.radio[0].set_value(page).run(timeout=60)
        assert not at.exception, page


def test_auditor_pages_and_lwd_notice(client, monkeypatch):
    _route_to(client, monkeypatch)
    at = _login(AppTest.from_file(APP, default_timeout=60).run(), "auditor@example.com")
    for page in ("Audit log", "Evaluation"):
        at.sidebar.radio[0].set_value(page).run(timeout=60)
        assert not at.exception, page
    at2 = _login(AppTest.from_file(APP, default_timeout=60).run(), "leavestoday@example.com")
    assert any("access ends" in w.value for w in at2.sidebar.warning)


def test_left_user_refused(client, monkeypatch):
    _route_to(client, monkeypatch)
    at = _login(AppTest.from_file(APP, default_timeout=60).run(), "left@example.com")
    assert any("access to this system has ended" in e.value for e in at.error)
