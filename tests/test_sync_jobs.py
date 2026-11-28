"""Tests for background sync jobs (app/sync_jobs.py) and their HTTP endpoints."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.auth as auth
import app.database as database
import app.scheduler as scheduler
import app.sync as sync
import app.sync_jobs as sync_jobs
import summarize
from app.database import get_db
from app.main import app
from app.models import Base, Repository, Summary, User
from app.models.sync_log import SyncLog


def make_pr(number):
    return SimpleNamespace(
        number=number,
        title=f"PR {number}",
        body="",
        merged_at=datetime(2026, 6, number, tzinfo=UTC),
        user=SimpleNamespace(login="me"),
        raw_data={"number": number},
    )


@pytest.fixture
def Session(monkeypatch):
    """One shared in-memory DB; jobs open their own sessions on it, like in production."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    return factory


@pytest.fixture
def db(Session):
    s = Session()
    yield s
    s.close()


@pytest.fixture
def repo(db):
    user = User(github_id=1, github_username="me", access_token=auth.encrypt_token("gh-token"))
    db.add(user)
    db.flush()
    r = Repository(user_id=user.id, github_repo_id=10, full_name="me/proj")
    db.add(r)
    db.commit()
    return r


@pytest.fixture
def pipeline(monkeypatch):
    """Stub GitHub + LLM. state['prs'] are the merged PRs; progress calls are recorded."""
    state = {"prs": [make_pr(1), make_pr(2), make_pr(3)], "fail_load": None, "progress_seen": []}

    def fake_load():
        if state["fail_load"]:
            raise state["fail_load"]
        return object()

    monkeypatch.setattr(sync, "fetch_merged_pull_requests", lambda *a, **k: list(state["prs"]))
    monkeypatch.setattr(sync, "extract_pr_evaluation_data", lambda pr: {"pr_number": pr.number})
    monkeypatch.setattr(sync, "build_prompt", lambda info, item_type="pr": "p")
    monkeypatch.setattr(sync, "load_anthropic_client", fake_load)
    monkeypatch.setattr(sync, "call_anthropic", lambda *a, **k: {"summary": "did it", "is_resume_worthy": True})
    monkeypatch.setattr(sync, "parse_llm_response", lambda r: dict(r))
    return state


def fresh(db, model, id_):
    db.expire_all()
    return db.get(model, id_)


# --- start_sync / run_sync_job ----------------------------------------------


def test_start_sync_records_running_log(db, repo):
    log = sync_jobs.start_sync(db, repo.id)
    assert log.status == "running" and log.finished_at is None and log.prs_total is None


def test_second_start_while_running_is_refused(db, repo):
    first = sync_jobs.start_sync(db, repo.id)
    with pytest.raises(sync_jobs.SyncAlreadyRunning) as exc:
        sync_jobs.start_sync(db, repo.id)
    assert exc.value.log.id == first.id
    assert db.query(SyncLog).count() == 1


def test_stale_running_log_does_not_block(db, repo):
    old = sync_jobs.start_sync(db, repo.id)
    old.synced_at = datetime.now(UTC) - sync_jobs.STALE_AFTER - timedelta(minutes=1)
    db.commit()
    new = sync_jobs.start_sync(db, repo.id)
    assert new.id != old.id


def test_job_success_updates_log_and_repo(db, repo, pipeline):
    log = sync_jobs.start_sync(db, repo.id)

    sync_jobs.run_sync_job(log.id)

    log = fresh(db, SyncLog, log.id)
    assert (log.status, log.prs_synced, log.prs_skipped, log.prs_total) == ("success", 3, 0, 3)
    assert log.finished_at is not None and log.error_message is None
    assert db.get(Repository, repo.id).last_synced_at is not None
    assert db.query(Summary).count() == 3


def test_job_reports_progress_while_running(db, repo, pipeline, Session, monkeypatch):
    """Progress is committed after each PR, so a separate session (the
    status endpoint) sees it before the job finishes."""
    seen = []
    real_call = sync.call_anthropic

    def call_and_peek(*a, **k):
        other = Session()
        try:
            row = other.query(SyncLog).one()
            seen.append((row.status, row.prs_synced, row.prs_total))
        finally:
            other.close()
        return {"summary": "x"}

    monkeypatch.setattr(sync, "call_anthropic", call_and_peek)
    log = sync_jobs.start_sync(db, repo.id)
    sync_jobs.run_sync_job(log.id)

    assert seen == [("running", 0, 3), ("running", 1, 3), ("running", 2, 3)]


def test_job_failure_records_error_message(db, repo, pipeline):
    pipeline["fail_load"] = summarize.LLMUnavailable("Local LLM server at http://localhost:1234 is not reachable.")
    log = sync_jobs.start_sync(db, repo.id)

    sync_jobs.run_sync_job(log.id)

    log = fresh(db, SyncLog, log.id)
    assert log.status == "error" and "not reachable" in log.error_message
    assert log.finished_at is not None
    assert db.get(Repository, repo.id).last_synced_at is None  # no cooldown after a failed run


def test_job_with_expired_github_auth_records_error(db, repo, pipeline):
    user = db.get(User, repo.user_id)
    auth.apply_token_response(
        user,
        {"access_token": "a", "expires_in": -10, "refresh_token": "r", "refresh_token_expires_in": -10},
    )
    db.commit()
    log = sync_jobs.start_sync(db, repo.id)

    sync_jobs.run_sync_job(log.id)

    log = fresh(db, SyncLog, log.id)
    assert log.status == "error" and "expired" in log.error_message


def test_mark_interrupted_runs(db, repo):
    log = sync_jobs.start_sync(db, repo.id)
    assert sync_jobs.mark_interrupted_runs() == 1
    log = fresh(db, SyncLog, log.id)
    assert log.status == "error" and "restarted" in log.error_message and log.finished_at is not None


# --- scheduler --------------------------------------------------------------


def test_nightly_run_syncs_each_repo_and_skips_running_ones(db, repo, pipeline):
    other = Repository(user_id=repo.user_id, github_repo_id=11, full_name="me/busy")
    db.add(other)
    db.commit()
    busy_log = sync_jobs.start_sync(db, other.id)  # e.g. user clicked Sync just now

    scheduler._run_all_syncs()

    db.expire_all()
    proj_logs = db.query(SyncLog).filter_by(repo_id=repo.id).all()
    assert [l.status for l in proj_logs] == ["success"]
    busy_logs = db.query(SyncLog).filter_by(repo_id=other.id).all()
    assert [l.id for l in busy_logs] == [busy_log.id]  # not started a second time


# --- HTTP endpoints ---------------------------------------------------------


@pytest.fixture
def client(db, repo, monkeypatch):
    submitted = []
    monkeypatch.setattr(sync_jobs, "submit", lambda log_id: submitted.append(log_id))
    app.dependency_overrides[get_db] = lambda: db
    c = TestClient(app, follow_redirects=False)
    c.cookies.set("session", auth.create_session_cookie(repo.user_id))
    c.submitted = submitted
    yield c
    app.dependency_overrides.clear()


def test_sync_button_starts_job_and_returns_202(client, db, repo):
    resp = client.post(f"/repos/{repo.id}/sync")

    assert resp.status_code == 202
    body = resp.json()
    assert body["status"] == "running" and body["total"] is None
    assert client.submitted == [body["log_id"]]


def test_sync_button_while_running_returns_409_with_progress(client, db, repo):
    log = sync_jobs.start_sync(db, repo.id)
    log.prs_synced, log.prs_total = 2, 5
    db.commit()

    resp = client.post(f"/repos/{repo.id}/sync")

    assert resp.status_code == 409
    assert resp.json()["log_id"] == log.id and resp.json()["synced"] == 2 and resp.json()["total"] == 5
    assert client.submitted == []


def test_sync_button_respects_cooldown(client, db, repo):
    repo.last_synced_at = datetime.now(UTC)
    db.commit()
    assert client.post(f"/repos/{repo.id}/sync").status_code == 429
    assert client.submitted == []


def test_status_endpoint_follows_job_to_completion(client, db, repo, pipeline):
    assert client.get(f"/repos/{repo.id}/sync-status").json() == {"status": "never"}

    log_id = client.post(f"/repos/{repo.id}/sync").json()["log_id"]
    assert client.get(f"/repos/{repo.id}/sync-status").json()["status"] == "running"

    sync_jobs.run_sync_job(log_id)  # what the thread pool would do

    s = client.get(f"/repos/{repo.id}/sync-status").json()
    assert (s["status"], s["synced"], s["total"]) == ("success", 3, 3)
    assert s["finished_at"] is not None


def test_status_endpoint_reports_stale_run_as_error(client, db, repo):
    log = sync_jobs.start_sync(db, repo.id)
    log.synced_at = datetime.now(UTC) - sync_jobs.STALE_AFTER - timedelta(minutes=1)
    db.commit()

    s = client.get(f"/repos/{repo.id}/sync-status").json()

    assert s["status"] == "error" and "stopped responding" in s["error"]


def test_status_endpoint_hides_other_users_repos(client, db):
    stranger = User(github_id=2, github_username="other", access_token=auth.encrypt_token("t"))
    db.add(stranger)
    db.flush()
    theirs = Repository(user_id=stranger.id, github_repo_id=99, full_name="other/x")
    db.add(theirs)
    db.commit()

    assert client.get(f"/repos/{theirs.id}/sync-status").status_code == 404
    assert client.post(f"/repos/{theirs.id}/sync").status_code == 404


def test_repos_page_resumes_polling_for_running_sync(client, db, repo, monkeypatch):
    import app.repos as repos

    async def no_listing(token):
        return None

    monkeypatch.setattr(repos, "_list_accessible_repos", no_listing)
    sync_jobs.start_sync(db, repo.id)

    html = client.get("/repos").text

    assert f"poll({repo.id});" in html
