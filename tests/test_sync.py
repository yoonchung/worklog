"""Tests for incremental, author-filtered sync (app/sync.py, scripts/fetch.py).

Runs against in-memory SQLite with GitHub and Anthropic stubbed out, so no
network, API keys, or local Postgres are needed.
"""
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.sync as sync
import fetch
from app.models import Base, PullRequest, Repository, Summary, User


def make_pr(number, login="me", merged=True):
    return SimpleNamespace(
        number=number,
        title=f"PR {number}",
        body=f"body {number}",
        merged_at=datetime(2026, 6, number, tzinfo=UTC) if merged else None,
        user=SimpleNamespace(login=login) if login else None,
        raw_data={"number": number},
    )


@pytest.fixture
def session():
    # StaticPool + check_same_thread=False: one in-memory DB that the
    # TestClient's worker thread can share.
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


@pytest.fixture
def repo(session):
    user = User(github_id=1, github_username="me", access_token="enc")
    session.add(user)
    session.flush()
    r = Repository(user_id=user.id, github_repo_id=10, full_name="me/proj")
    session.add(r)
    session.commit()
    return r


@pytest.fixture
def stub_pipeline(monkeypatch):
    """Stub GitHub fetch and Claude calls; record what was requested."""
    calls = {"fetch_author": [], "extracted": [], "llm": 0}
    state = {"prs": [], "llm_result": {"summary": "did X", "is_resume_worthy": True, "notes": "ai note"}}

    def fake_fetch(full_name, token, max_prs=None, author=None):
        calls["fetch_author"].append(author)
        return list(state["prs"])

    def fake_extract(pr):
        calls["extracted"].append(pr.number)
        return {"pr_number": pr.number, "commit_messages": ["c"]}

    def fake_llm(client, prompt, model=None, max_tokens=None, **kwargs):
        calls["llm"] += 1
        return state["llm_result"]

    monkeypatch.setattr(sync, "fetch_merged_pull_requests", fake_fetch)
    monkeypatch.setattr(sync, "extract_pr_evaluation_data", fake_extract)
    monkeypatch.setattr(sync, "build_facts_prompt", lambda info: "prompt")
    monkeypatch.setattr(sync, "load_anthropic_client", lambda: object())
    monkeypatch.setattr(sync, "call_anthropic", fake_llm)
    monkeypatch.setattr(sync, "parse_llm_response", lambda resp: dict(resp))
    return calls, state


def test_first_sync_summarizes_all_and_filters_by_owner(session, repo, stub_pipeline):
    calls, state = stub_pipeline
    state["prs"] = [make_pr(1), make_pr(2)]

    result = sync.run_sync(repo, "token", session)

    assert calls["fetch_author"] == ["me"]
    assert calls["llm"] == 2
    assert result == {"synced": 2, "skipped": 0, "already_summarized": 0, "total": 2}
    assert session.query(Summary).count() == 2


def test_resync_only_summarizes_new_prs(session, repo, stub_pipeline):
    calls, state = stub_pipeline
    state["prs"] = [make_pr(1), make_pr(2)]
    sync.run_sync(repo, "token", session)

    state["prs"] = [make_pr(1), make_pr(2), make_pr(3)]
    calls["llm"] = 0
    calls["extracted"].clear()
    result = sync.run_sync(repo, "token", session)

    assert calls["llm"] == 1
    # Already-summarized PRs are skipped before their details are fetched.
    assert calls["extracted"] == [3]
    assert result == {"synced": 1, "skipped": 0, "already_summarized": 2, "total": 3}


def test_resync_with_nothing_new_makes_no_llm_calls(session, repo, stub_pipeline, monkeypatch):
    calls, state = stub_pipeline
    state["prs"] = [make_pr(1)]
    sync.run_sync(repo, "token", session)

    def no_client():
        raise AssertionError("client should not be created when nothing is pending")

    monkeypatch.setattr(sync, "load_anthropic_client", no_client)
    calls["llm"] = 0
    result = sync.run_sync(repo, "token", session)

    assert calls["llm"] == 0
    assert result["synced"] == 0 and result["already_summarized"] == 1


def test_resync_preserves_user_stars_and_notes(session, repo, stub_pipeline):
    calls, state = stub_pipeline
    state["prs"] = [make_pr(1)]
    sync.run_sync(repo, "token", session)

    summary = session.query(Summary).one()
    summary.is_resume_worthy = False
    summary.user_notes = "my own note"
    session.commit()

    sync.run_sync(repo, "token", session)

    session.refresh(summary)
    assert summary.is_resume_worthy is False
    assert summary.user_notes == "my own note"


def test_save_over_existing_summary_keeps_user_fields(session, repo):
    """Even if _save_pr_and_summary is reached for a PR that has a summary
    (e.g. two syncs racing), only the generated text is refreshed."""
    pr_obj = make_pr(1)
    sync._save_pr_and_summary(session, repo.id, pr_obj, {}, {"summary": "v1", "is_resume_worthy": True, "notes": "ai"})
    summary = session.query(Summary).one()
    summary.is_resume_worthy = False
    summary.user_notes = "mine"
    session.flush()

    sync._save_pr_and_summary(session, repo.id, pr_obj, {}, {"summary": "v2", "is_resume_worthy": True, "notes": "ai2"})

    session.refresh(summary)
    assert summary.summary_text == "v2"
    assert summary.is_resume_worthy is False
    assert summary.user_notes == "mine"


def test_failed_pr_is_retried_next_sync(session, repo, stub_pipeline, monkeypatch):
    calls, state = stub_pipeline
    state["prs"] = [make_pr(1), make_pr(2)]

    def flaky(client, prompt, model=None, max_tokens=None, **kwargs):
        calls["llm"] += 1
        if calls["llm"] == 2:
            raise RuntimeError("API down")
        return state["llm_result"]

    monkeypatch.setattr(sync, "call_anthropic", flaky)
    first = sync.run_sync(repo, "token", session)
    assert first["synced"] == 1 and first["skipped"] == 1

    second = sync.run_sync(repo, "token", session)
    assert second["synced"] == 1 and second["already_summarized"] == 1
    assert session.query(Summary).count() == 2


def test_extract_failure_skips_pr_instead_of_aborting(session, repo, stub_pipeline, monkeypatch):
    calls, state = stub_pipeline
    state["prs"] = [make_pr(1), make_pr(2)]

    def bad_extract(pr):
        if pr.number == 1:
            raise RuntimeError("GitHub 502")
        return {"pr_number": pr.number}

    monkeypatch.setattr(sync, "extract_pr_evaluation_data", bad_extract)
    result = sync.run_sync(repo, "token", session)

    assert result["synced"] == 1 and result["skipped"] == 1


# --- scripts/fetch.py -------------------------------------------------------


class FakeGithub:
    pulls = []

    def __init__(self, auth=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_repo(self, name):
        return SimpleNamespace(get_pulls=lambda **kw: iter(FakeGithub.pulls))


@pytest.fixture
def fake_github(monkeypatch):
    monkeypatch.setattr(fetch, "Github", FakeGithub)
    monkeypatch.setattr(fetch.Auth, "Token", lambda token: None)
    return FakeGithub


def test_fetch_filters_by_author_case_insensitive(fake_github):
    fake_github.pulls = [
        make_pr(1, login="Me"),
        make_pr(2, login="teammate"),
        make_pr(3, login="me", merged=False),
        make_pr(4, login=None),  # deleted ("ghost") user
        make_pr(5, login="me"),
    ]
    prs = fetch.fetch_merged_pull_requests("me/proj", "t", author="me")
    assert [p.number for p in prs] == [1, 5]


def test_fetch_without_author_returns_all_merged(fake_github):
    fake_github.pulls = [make_pr(1, login="a"), make_pr(2, login="b", merged=False), make_pr(3, login="c")]
    prs = fetch.fetch_merged_pull_requests("me/proj", "t")
    assert [p.number for p in prs] == [1, 3]


def test_fetch_does_not_call_is_merged(fake_github):
    pr = make_pr(1, login="me")
    pr.is_merged = lambda: pytest.fail("is_merged() costs an API call per PR")
    fake_github.pulls = [pr]
    assert len(fetch.fetch_merged_pull_requests("me/proj", "t", author="me")) == 1


def test_fetch_respects_max_prs_after_filtering(fake_github):
    fake_github.pulls = [make_pr(1, login="x"), make_pr(2), make_pr(3), make_pr(4)]
    prs = fetch.fetch_merged_pull_requests("me/proj", "t", max_prs=2, author="me")
    assert [p.number for p in prs] == [2, 3]


# --- ai_tip -----------------------------------------------------------------


def test_new_summary_puts_tip_in_ai_tip_and_leaves_notes_empty(session, repo):
    sync._save_pr_and_summary(session, repo.id, make_pr(1), {}, {"summary": "s", "tip": "How many users?"})
    summary = session.query(Summary).one()
    assert summary.ai_tip == "How many users?"
    assert summary.user_notes is None


def test_old_prompt_notes_key_still_becomes_ai_tip(session, repo):
    sync._save_pr_and_summary(session, repo.id, make_pr(1), {}, {"summary": "s", "notes": "Add numbers."})
    assert session.query(Summary).one().ai_tip == "Add numbers."


@pytest.mark.parametrize("value", ["", "   ", None, 42])
def test_blank_or_invalid_tip_is_stored_as_null(session, repo, value):
    sync._save_pr_and_summary(session, repo.id, make_pr(1), {}, {"summary": "s", "tip": value})
    assert session.query(Summary).one().ai_tip is None


def test_refresh_updates_tip_but_not_user_notes(session, repo):
    pr = make_pr(1)
    sync._save_pr_and_summary(session, repo.id, pr, {}, {"summary": "v1", "tip": "old tip"})
    summary = session.query(Summary).one()
    summary.user_notes = "mine"
    session.flush()

    sync._save_pr_and_summary(session, repo.id, pr, {}, {"summary": "v2", "tip": "new tip"})

    session.refresh(summary)
    assert (summary.summary_text, summary.ai_tip, summary.user_notes) == ("v2", "new tip", "mine")


def test_prompt_asks_for_tip_not_notes():
    import summarize

    prompt = summarize.build_facts_prompt({"title": "t"})
    assert "- tip:" in prompt and "- notes:" not in prompt
    assert not hasattr(summarize, "build_prompt")  # the old bullet prompt is gone
