"""Tests for GitHub App sign-in, token refresh, and repo access (app/auth.py, app/repos.py)."""
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.auth as auth
import app.repos as repos
from app.database import get_db
from app.main import app
from app.models import Base, User

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def make_user(db, *, expires_in=None, refresh="r-old", refresh_expires_in=None):
    u = User(github_id=1, github_username="me")
    data = {"access_token": "a-old"}
    if expires_in is not None:
        data["expires_in"] = expires_in
    if refresh:
        data["refresh_token"] = refresh
    if refresh_expires_in is not None:
        data["refresh_token_expires_in"] = refresh_expires_in
    auth.apply_token_response(u, data, now=datetime.now(UTC))
    db.add(u)
    db.commit()
    return u


@pytest.fixture
def refresh_calls(monkeypatch):
    calls = []
    response = {
        "access_token": "a-new",
        "expires_in": 28800,
        "refresh_token": "r-new",
        "refresh_token_expires_in": 15897600,
    }

    def fake(refresh_token):
        calls.append(refresh_token)
        return dict(response)

    monkeypatch.setattr(auth, "_post_refresh", fake)
    return calls, response


# --- apply_token_response ---------------------------------------------------


def test_apply_expiring_token_response_encrypts_and_sets_expiry():
    u = User(github_id=1, github_username="me")
    auth.apply_token_response(
        u,
        {"access_token": "a", "expires_in": 28800, "refresh_token": "r", "refresh_token_expires_in": 15897600},
        now=NOW,
    )
    assert u.access_token != "a" and auth.decrypt_token(u.access_token) == "a"
    assert u.refresh_token != "r" and auth.decrypt_token(u.refresh_token) == "r"
    assert u.token_expires_at == NOW + timedelta(hours=8)
    assert u.refresh_token_expires_at == NOW + timedelta(seconds=15897600)


def test_apply_non_expiring_token_clears_refresh_fields():
    u = User(github_id=1, github_username="me", refresh_token="x", token_expires_at=NOW)
    auth.apply_token_response(u, {"access_token": "a"}, now=NOW)
    assert u.refresh_token is None and u.token_expires_at is None and u.refresh_token_expires_at is None


# --- get_access_token -------------------------------------------------------


def test_fresh_token_is_returned_without_refresh(db, refresh_calls):
    calls, _ = refresh_calls
    u = make_user(db, expires_in=3600)
    assert auth.get_access_token(u, db) == "a-old"
    assert calls == []


def test_non_expiring_token_is_returned_without_refresh(db, refresh_calls):
    calls, _ = refresh_calls
    u = make_user(db, refresh=None)
    assert auth.get_access_token(u, db) == "a-old"
    assert calls == []


def test_token_inside_refresh_margin_is_refreshed_and_saved(db, refresh_calls):
    calls, _ = refresh_calls
    u = make_user(db, expires_in=60, refresh_expires_in=86400)  # expires within the 5-min margin

    assert auth.get_access_token(u, db) == "a-new"
    assert calls == ["r-old"]

    db.expire_all()
    stored = db.get(User, u.id)
    assert auth.decrypt_token(stored.access_token) == "a-new"
    assert auth.decrypt_token(stored.refresh_token) == "r-new"
    assert auth.get_access_token(stored, db) == "a-new"
    assert calls == ["r-old"]  # second call uses the saved, fresh token


def test_rejected_refresh_raises_and_keeps_old_tokens(db, refresh_calls, monkeypatch):
    u = make_user(db, expires_in=-10)
    monkeypatch.setattr(auth, "_post_refresh", lambda rt: {"error": "bad_refresh_token"})

    with pytest.raises(auth.GitHubAuthExpired):
        auth.get_access_token(u, db)

    db.expire_all()
    assert auth.decrypt_token(db.get(User, u.id).refresh_token) == "r-old"


def test_expired_refresh_token_raises_without_calling_github(db, refresh_calls):
    calls, _ = refresh_calls
    u = make_user(db, expires_in=-10, refresh_expires_in=-10)
    with pytest.raises(auth.GitHubAuthExpired):
        auth.get_access_token(u, db)
    assert calls == []


def test_expired_token_without_refresh_token_raises(db, refresh_calls):
    u = make_user(db, expires_in=-10, refresh=None)
    with pytest.raises(auth.GitHubAuthExpired):
        auth.get_access_token(u, db)


# --- HTTP routes ------------------------------------------------------------


@pytest.fixture
def client(db):
    app.dependency_overrides[get_db] = lambda: db
    yield TestClient(app, follow_redirects=False)
    app.dependency_overrides.clear()


def login(client, user):
    client.cookies.set("session", auth.create_session_cookie(user.id))


def test_login_redirect_has_no_oauth_scope(client):
    resp = client.get("/auth/github")
    assert resp.status_code == 307
    loc = resp.headers["location"]
    assert loc.startswith("https://github.com/login/oauth/authorize?client_id=Iv1.testclient")
    assert "scope=" not in loc


class FakeResponse:
    def __init__(self, status_code, data):
        self.status_code = status_code
        self._data = data

    def json(self):
        return self._data


class FakeAsyncClient:
    """Stands in for httpx.AsyncClient; routes are matched by URL."""

    routes: dict = {}

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _match(self, url, params=None):
        key = url + (f"?page={params['page']}" if params and "page" in params else "")
        return FakeResponse(*self.routes.get(key, self.routes.get(url, (404, {}))))

    async def get(self, url, params=None, **kwargs):
        return self._match(url, params)

    async def post(self, url, **kwargs):
        return self._match(url)


@pytest.fixture
def fake_http(monkeypatch):
    FakeAsyncClient.routes = {}
    monkeypatch.setattr(auth.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(repos.httpx, "AsyncClient", FakeAsyncClient)
    return FakeAsyncClient.routes


def test_callback_stores_expiring_tokens(client, db, fake_http):
    fake_http[auth.GITHUB_TOKEN_URL] = (
        200,
        {"access_token": "a1", "expires_in": 28800, "refresh_token": "r1", "refresh_token_expires_in": 15897600},
    )
    fake_http["https://api.github.com/user"] = (200, {"id": 42, "login": "Me"})
    state = auth._signer().dumps("nonce")

    resp = client.get(f"/auth/callback?code=c&state={state}")

    assert resp.status_code == 307 and "session" in resp.cookies
    u = db.query(User).filter_by(github_id=42).one()
    assert u.github_username == "Me"
    assert auth.decrypt_token(u.access_token) == "a1"
    assert auth.decrypt_token(u.refresh_token) == "r1"
    assert u.token_expires_at is not None


def test_repos_page_lists_repos_shared_with_the_app(client, db, fake_http):
    u = make_user(db, refresh=None)
    login(client, u)
    fake_http["https://api.github.com/user/installations"] = (200, {"installations": [{"id": 7}]})
    fake_http["https://api.github.com/user/installations/7/repositories"] = (
        200,
        {"repositories": [{"full_name": "me/beta"}, {"full_name": "me/alpha"}]},
    )

    html = client.get("/repos").text

    assert '<option value="me/alpha">' in html and '<option value="me/beta">' in html
    assert html.index("me/alpha") < html.index("me/beta")
    assert "https://github.com/apps/worklog-test/installations/new" in html


def test_repos_page_paginates_installation_repos(client, db, fake_http):
    u = make_user(db, refresh=None)
    login(client, u)
    base = "https://api.github.com/user/installations/7/repositories"
    fake_http["https://api.github.com/user/installations"] = (200, {"installations": [{"id": 7}]})
    fake_http[base + "?page=1"] = (200, {"repositories": [{"full_name": f"me/r{i:03}"} for i in range(100)]})
    fake_http[base + "?page=2"] = (200, {"repositories": [{"full_name": "me/last"}]})

    html = client.get("/repos").text

    assert '<option value="me/r099">' in html and '<option value="me/last">' in html


def test_repos_page_without_access_prompts_to_choose_repos(client, db, fake_http):
    u = make_user(db, refresh=None)
    login(client, u)
    fake_http["https://api.github.com/user/installations"] = (200, {"installations": []})

    html = client.get("/repos").text

    assert "can't see any of your repositories yet" in html
    assert "Choose repositories on GitHub" in html


def test_repos_page_falls_back_to_text_box_when_listing_fails(client, db, fake_http):
    u = make_user(db, refresh=None)
    login(client, u)
    fake_http["https://api.github.com/user/installations"] = (403, {})  # e.g. old OAuth App token

    html = client.get("/repos").text

    assert 'name="full_name" placeholder="owner/repo"' in html


def _connect(db, user, full_name):
    from app.models import Repository

    db.add(Repository(user_id=user.id, github_repo_id=hash(full_name) % 10_000, full_name=full_name))
    db.commit()


def test_connected_repo_without_app_access_is_flagged(client, db, fake_http):
    u = make_user(db, refresh=None)
    login(client, u)
    _connect(db, u, "me/old")  # connected before the GitHub App
    _connect(db, u, "Me/Shared")
    fake_http["https://api.github.com/user/installations"] = (200, {"installations": [{"id": 7}]})
    fake_http["https://api.github.com/user/installations/7/repositories"] = (
        200,
        {"repositories": [{"full_name": "me/shared"}]},
    )

    html = client.get("/repos").text

    assert html.count("WorkLog can't read this repo") == 1
    old_row = html[html.index("me/old"):html.index("Me/Shared")]
    assert "WorkLog can't read this repo" in old_row


def test_connected_repos_not_flagged_when_listing_fails(client, db, fake_http):
    u = make_user(db, refresh=None)
    login(client, u)
    _connect(db, u, "me/old")
    fake_http["https://api.github.com/user/installations"] = (403, {})

    assert "WorkLog can't read this repo" not in client.get("/repos").text


def test_add_repo_without_access_explains_how_to_grant_it(client, db, fake_http):
    u = make_user(db, refresh=None)
    login(client, u)

    resp = client.post("/repos", data={"full_name": "me/private"})

    assert resp.status_code == 404
    assert "doesn't have access" in resp.json()["detail"]
    assert "installations/new" in resp.json()["detail"]


def test_sync_with_expired_authorization_returns_401_message(client, db, refresh_calls, monkeypatch):
    u = make_user(db, expires_in=-10, refresh_expires_in=-10)
    login(client, u)
    from app.models import Repository

    db.add(Repository(user_id=u.id, github_repo_id=1, full_name="me/proj"))
    db.commit()
    repo_id = db.query(Repository).one().id

    resp = client.post(f"/repos/{repo_id}/sync")

    assert resp.status_code == 401
    assert "sign in again" in resp.json()["detail"]


def test_page_load_with_expired_authorization_redirects_to_sign_in(client, db, refresh_calls):
    u = make_user(db, expires_in=-10, refresh_expires_in=-10)
    login(client, u)

    resp = client.get("/repos")

    assert resp.status_code == 307 and resp.headers["location"] == "/auth/github"
