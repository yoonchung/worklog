"""Tests for the account page and self-serve account deletion (app/account.py)."""
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.account as account
import app.auth as auth
import app.database as database
import app.sync_jobs as sync_jobs
from app.database import get_db
from app.main import app
from app.models import Base, PullRequest, Repository, Summary, User
from app.models.sync_log import SyncLog


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    s = factory()
    yield s
    s.close()


def make_user(db, github_id, login, *, expired=False):
    u = User(github_id=github_id, github_username=login)
    data = {"access_token": f"token-{login}"}
    if expired:
        data.update(expires_in=-10, refresh_token="r", refresh_token_expires_in=-10)
    auth.apply_token_response(u, data)
    db.add(u)
    db.flush()
    repo = Repository(user_id=u.id, github_repo_id=github_id * 100, full_name=f"{login}/proj")
    db.add(repo)
    db.flush()
    pr = PullRequest(repo_id=repo.id, github_pr_number=1, title="PR", merged_at=datetime.now(UTC))
    db.add(pr)
    db.flush()
    db.add(Summary(pull_request_id=pr.id, summary_text="did it", is_resume_worthy=True, user_notes="mine"))
    db.add(SyncLog(repo_id=repo.id, synced_at=datetime.now(UTC), status="success", prs_synced=1, prs_skipped=0))
    db.commit()
    return u


@pytest.fixture
def revoked(monkeypatch):
    calls = []
    result = {"ok": True}

    def fake_revoke(token):
        calls.append(token)
        return result["ok"]

    monkeypatch.setattr(account, "revoke_github_authorization", fake_revoke)
    return calls, result


@pytest.fixture
def client(db):
    app.dependency_overrides[get_db] = lambda: db
    yield TestClient(app, follow_redirects=False)
    app.dependency_overrides.clear()


def login(client, user):
    client.cookies.set("session", auth.create_session_cookie(user.id))


def counts(db):
    db.expire_all()
    return {m.__tablename__: db.query(m).count() for m in (User, Repository, PullRequest, Summary, SyncLog)}


# --- page ---------------------------------------------------------------------


def test_account_page_shows_what_will_be_deleted(client, db):
    me = make_user(db, 1, "me")
    login(client, me)

    html = client.get("/account").text

    assert "Signed in with GitHub as <strong>me</strong>" in html
    assert "your 1 connected repository and 1 pull request" in html
    assert "your 0 tailored versions" in html
    assert 'action="/account/delete"' in html
    assert "https://github.com/settings/installations" in html


def test_account_page_requires_sign_in(client):
    resp = client.get("/account")
    assert resp.status_code == 307 and resp.headers["location"] == "/auth/github"


@pytest.mark.parametrize("path", ["/repos", "/history", "/tailor", "/account"])
def test_nav_links_to_account(client, db, path, monkeypatch):
    import app.repos as repos

    async def no_listing(token):
        return None

    monkeypatch.setattr(repos, "_list_accessible_repos", no_listing)
    login(client, make_user(db, 1, "me"))
    html = client.get(path).text
    assert 'href="/account"' in html and ">Account</a>" in html
    # exactly one nav item is marked as the current page: the one for this path
    assert html.count('aria-current="page"') == 1
    assert f'<a href="{path}" aria-current="page">' in html


# --- deletion -----------------------------------------------------------------


def test_delete_removes_everything_for_the_user_only(client, db, revoked):
    calls, _ = revoked
    me = make_user(db, 1, "me")
    make_user(db, 2, "other")
    login(client, me)

    resp = client.post("/account/delete", data={"confirm_username": "me"})

    assert resp.status_code == 303 and resp.headers["location"] == "/?account_deleted=1"
    assert calls == ["token-me"]  # revoked with the user's own token
    assert counts(db) == {"users": 1, "repositories": 1, "pull_requests": 1, "summaries": 1, "sync_logs": 1}
    assert db.query(User).one().github_username == "other"


def test_delete_clears_session_cookie(client, db, revoked):
    me = make_user(db, 1, "me")
    login(client, me)

    resp = client.post("/account/delete", data={"confirm_username": "me"})

    cookie = next(c for c in resp.headers.get_list("set-cookie") if c.startswith("session="))
    assert "Max-Age=0" in cookie or "expires=" in cookie.lower()


def test_confirmation_is_case_insensitive_and_trimmed(client, db, revoked):
    me = make_user(db, 1, "MeUser")
    login(client, me)
    assert client.post("/account/delete", data={"confirm_username": "  meuser "}).status_code == 303
    assert counts(db)["users"] == 0


@pytest.mark.parametrize("typed", ["", "someone-else", "me2"])
def test_wrong_confirmation_deletes_nothing(client, db, revoked, typed):
    calls, _ = revoked
    me = make_user(db, 1, "me")
    login(client, me)

    resp = client.post("/account/delete", data={"confirm_username": typed})

    assert resp.status_code == 400
    assert "Type your GitHub username, me, to confirm." in resp.text
    assert calls == []
    assert counts(db)["users"] == 1 and counts(db)["summaries"] == 1


def test_delete_requires_sign_in(client, db, revoked):
    make_user(db, 1, "me")
    resp = client.post("/account/delete", data={"confirm_username": "me"})
    assert resp.status_code == 307
    assert counts(db)["users"] == 1


def test_delete_is_post_only(client, db):
    login(client, make_user(db, 1, "me"))
    assert client.get("/account/delete").status_code == 405


def test_failed_revoke_still_deletes_and_warns(client, db, revoked):
    _, result = revoked
    result["ok"] = False
    login(client, make_user(db, 1, "me"))

    resp = client.post("/account/delete", data={"confirm_username": "me"})

    assert resp.headers["location"] == "/?account_deleted=1&revoke_failed=1"
    assert counts(db)["users"] == 0


def test_expired_authorization_skips_revoke_and_deletes(client, db, revoked):
    calls, _ = revoked
    login(client, make_user(db, 1, "me", expired=True))

    resp = client.post("/account/delete", data={"confirm_username": "me"})

    assert resp.status_code == 303 and "revoke_failed" not in resp.headers["location"]
    assert calls == []  # nothing usable to revoke with
    assert counts(db)["users"] == 0


def test_sync_job_for_deleted_account_does_nothing(client, db, revoked):
    me = make_user(db, 1, "me")
    repo_id = db.query(Repository).filter_by(user_id=me.id).one().id
    log = sync_jobs.start_sync(db, repo_id)  # a sync queued just before deletion
    log_id = log.id
    login(client, me)
    client.post("/account/delete", data={"confirm_username": "me"})

    sync_jobs.run_sync_job(log_id)  # must not crash or recreate data

    assert counts(db) == {"users": 0, "repositories": 0, "pull_requests": 0, "summaries": 0, "sync_logs": 0}


# --- landing notice -----------------------------------------------------------


def test_landing_shows_deleted_notice(client):
    html = client.get("/?account_deleted=1").text
    assert "Your WorkLog account has been deleted" in html
    assert "couldn't confirm" not in html


def test_landing_shows_revoke_warning(client):
    html = client.get("/?account_deleted=1&revoke_failed=1").text
    assert "couldn't confirm that GitHub revoked" in html


def test_landing_without_flag_has_no_notice(client):
    assert "has been deleted" not in client.get("/").text


# --- revoke helper ------------------------------------------------------------


class FakeResp:
    def __init__(self, status_code):
        self.status_code = status_code


@pytest.mark.parametrize("status, expected", [(204, True), (404, True), (401, False), (500, False)])
def test_revoke_helper_status_handling(monkeypatch, status, expected):
    seen = {}

    def fake_request(method, url, auth=None, json=None, headers=None, timeout=None):
        seen.update(method=method, url=url, auth=auth, json=json)
        return FakeResp(status)

    monkeypatch.setattr(auth.httpx, "request", fake_request)

    assert auth.revoke_github_authorization("tok") is expected
    assert seen["method"] == "DELETE"
    assert seen["url"] == f"https://api.github.com/applications/{auth.GITHUB_CLIENT_ID}/grant"
    assert seen["auth"] == (auth.GITHUB_CLIENT_ID, auth.GITHUB_CLIENT_SECRET)
    assert seen["json"] == {"access_token": "tok"}


def test_revoke_helper_network_error(monkeypatch):
    def boom(*a, **k):
        raise auth.httpx.ConnectError("down")

    monkeypatch.setattr(auth.httpx, "request", boom)
    assert auth.revoke_github_authorization("tok") is False
