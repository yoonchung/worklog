"""Tests for the public pages: landing, privacy policy, terms."""
import pytest
from fastapi.testclient import TestClient

import app.auth as auth
import app.main as main
from app.main import app


@pytest.fixture
def client():
    return TestClient(app, follow_redirects=False)


@pytest.mark.parametrize("path", ["/", "/privacy", "/terms"])
def test_public_pages_render_without_sign_in(client, path):
    resp = client.get(path)
    assert resp.status_code == 200
    html = resp.text
    assert 'href="/auth/github"' in html  # sign-in in the header
    assert 'href="/privacy"' in html and 'href="/terms"' in html


def test_landing_page_states_access_and_price(client):
    html = client.get("/").text
    assert "Free during beta" in html
    assert "Contents" in html  # never requests access to code
    assert "Only PRs you opened are summarized" in html
    assert "weekly" not in html.lower()  # not built yet; don't promise it


def test_signed_in_visitor_skips_landing(client):
    client.cookies.set("session", auth.create_session_cookie(1))
    resp = client.get("/")
    assert resp.status_code == 307 and resp.headers["location"] == "/repos"


def test_bad_session_cookie_still_shows_landing(client):
    client.cookies.set("session", "tampered")
    assert client.get("/").status_code == 200


def test_contact_links_use_contact_email_when_set(client, monkeypatch):
    monkeypatch.setattr(main, "CONTACT_EMAIL", "hello@example.com")
    html = client.get("/privacy").text
    assert 'href="mailto:hello@example.com"' in html
    assert main.CONTACT_FALLBACK_URL not in html


def test_contact_links_fall_back_to_issue_tracker(client, monkeypatch):
    monkeypatch.setattr(main, "CONTACT_EMAIL", "")
    html = client.get("/terms").text
    assert f'href="{main.CONTACT_FALLBACK_URL}"' in html


def test_legal_pages_show_last_updated_date(client):
    for path in ("/privacy", "/terms"):
        assert f"Last updated {main.LEGAL_UPDATED}" in client.get(path).text
