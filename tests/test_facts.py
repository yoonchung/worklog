"""Tests for PR fact extraction (scripts/summarize.py facts helpers, app/sync.py)."""
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.sync as sync
import summarize
from app.models import Base, Repository, Summary, User

GOOD = {
    "summary": "Added incremental sync.",
    "what": "Skipped already-summarized PRs to cut API calls.",
    "work_type": "performance",
    "areas": ["backend"],
    "technologies": ["Python", "PostgreSQL"],
    "scale": "",
    "impact": "",
    "one_liner": "incremental sync python postgresql api calls",
    "is_resume_worthy": True,
    "tip": "How many API calls did this save per sync?",
}


# --- normalize_facts ----------------------------------------------------------


def test_normalize_keeps_valid_facts():
    assert summarize.normalize_facts(GOOD) == GOOD


def test_normalize_defaults_everything_for_garbage():
    facts = summarize.normalize_facts({"summary": 42, "areas": "backend", "is_resume_worthy": "yes"})
    assert facts == {
        "summary": "", "what": "", "work_type": "other", "areas": [], "technologies": [],
        "scale": "", "impact": "", "one_liner": "", "is_resume_worthy": False, "tip": "",
    }
    assert summarize.normalize_facts("not a dict")["work_type"] == "other"


def test_normalize_filters_unknown_enums_and_dedupes():
    facts = summarize.normalize_facts({**GOOD, "work_type": "Rocket", "areas": ["Backend", "space", "backend"],
                                       "technologies": ["Python", "Python", "", 3]})
    assert facts["work_type"] == "other"
    assert facts["areas"] == ["backend"]
    assert facts["technologies"] == ["Python"]


def test_normalize_falls_back_to_summary_and_old_notes_key():
    facts = summarize.normalize_facts({"summary": "Did a thing.", "notes": "Add numbers?"})
    assert facts["what"] == "Did a thing." and facts["one_liner"] == "Did a thing."
    assert facts["tip"] == "Add numbers?"


def test_normalize_bounds_lengths():
    facts = summarize.normalize_facts({**GOOD, "summary": "x" * 5000, "technologies": [f"t{i}" for i in range(50)]})
    assert len(facts["summary"]) == 400 and len(facts["technologies"]) == 12


def test_schema_and_prompt_agree():
    assert set(summarize.FACTS_SCHEMA["required"]) == set(GOOD)
    assert summarize.FACTS_SCHEMA["additionalProperties"] is False
    prompt = summarize.build_facts_prompt({"title": "Add sync", "body": "details"})
    for field in GOOD:
        assert f"- {field}:" in prompt
    assert "Never invent numbers" in prompt
    assert "Add sync" in prompt


# --- call_anthropic / parse ---------------------------------------------------


class RecordingClient:
    def __init__(self, local_model=None, local=False):
        if local:
            self.worklog_local_model = local_model
        self.kwargs = None
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.kwargs = kwargs
        return "resp"


def test_claude_api_call_sends_schema_and_effort():
    c = RecordingClient()
    summarize.call_anthropic(c, "p", model="claude-haiku-5-5", max_tokens=2048,
                             json_schema=summarize.FACTS_SCHEMA, effort="low")
    assert c.kwargs["model"] == "claude-haiku-5-5"
    assert c.kwargs["output_config"] == {
        "effort": "low",
        "format": {"type": "json_schema", "schema": summarize.FACTS_SCHEMA},
    }


def test_call_without_options_sends_no_output_config():
    c = RecordingClient()
    summarize.call_anthropic(c, "p")
    assert "output_config" not in c.kwargs


def test_local_call_omits_output_config_and_uses_local_model():
    c = RecordingClient(local=True, local_model="google/gemma-4-26b-a4b-qat")
    summarize.call_anthropic(c, "p", model="claude-haiku-5-5", json_schema=summarize.FACTS_SCHEMA, effort="low")
    assert "output_config" not in c.kwargs
    assert c.kwargs["model"] == "google/gemma-4-26b-a4b-qat"


def test_parse_skips_thinking_blocks():
    resp = SimpleNamespace(content=[
        SimpleNamespace(type="thinking", thinking="", text=None),
        SimpleNamespace(type="text", text='{"summary": "ok"}'),
    ])
    assert summarize.parse_llm_response(resp) == {"summary": "ok"}


# --- sync stores facts and re-extracts old summaries ---------------------------


def make_pr(number):
    return SimpleNamespace(number=number, title=f"PR {number}", body="", merged_at=datetime(2026, 6, number, tzinfo=UTC),
                           user=SimpleNamespace(login="me"), raw_data={"number": number})


@pytest.fixture
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


@pytest.fixture
def repo(session):
    u = User(github_id=1, github_username="me", access_token="enc")
    session.add(u)
    session.flush()
    r = Repository(user_id=u.id, github_repo_id=10, full_name="me/proj")
    session.add(r)
    session.commit()
    return r


@pytest.fixture
def pipeline(monkeypatch):
    calls = {"llm": [], "prs": [make_pr(1), make_pr(2)]}

    def fake_llm(client, prompt, **kwargs):
        calls["llm"].append(kwargs)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=__import__("json").dumps(GOOD))])

    monkeypatch.setattr(sync, "fetch_merged_pull_requests", lambda *a, **k: list(calls["prs"]))
    monkeypatch.setattr(sync, "extract_pr_evaluation_data", lambda pr: {"pr_number": pr.number, "title": pr.title})
    monkeypatch.setattr(sync, "load_anthropic_client", lambda: object())
    monkeypatch.setattr(sync, "call_anthropic", fake_llm)
    return calls


def test_sync_extracts_facts_with_haiku_schema_and_low_effort(session, repo, pipeline):
    sync.run_sync(repo, "t", session)

    assert pipeline["llm"][0]["model"] == "claude-haiku-5-5"
    assert pipeline["llm"][0]["json_schema"] is summarize.FACTS_SCHEMA
    assert pipeline["llm"][0]["effort"] == "low"
    s = session.query(Summary).first()
    assert s.facts == GOOD and s.facts_version == summarize.FACTS_VERSION
    assert s.summary_text == GOOD["summary"] and s.ai_tip == GOOD["tip"]


def test_pre_facts_summaries_are_re_extracted_keeping_stars_and_notes(session, repo, pipeline):
    # a summary from before facts existed, which the user starred and annotated
    sync._save_pr_and_summary(session, repo.id, make_pr(1), {}, {"summary": "old text", "is_resume_worthy": False})
    old = session.query(Summary).one()
    old.is_resume_worthy, old.user_notes = True, "cut costs 30%"
    session.commit()
    assert old.facts_version is None

    result = sync.run_sync(repo, "t", session)

    assert result["synced"] == 2 and result["already_summarized"] == 0
    session.refresh(old)
    assert old.facts == GOOD and old.summary_text == GOOD["summary"]
    assert old.is_resume_worthy is True and old.user_notes == "cut costs 30%"
    assert session.query(Summary).count() == 2  # updated in place, not duplicated


def test_current_version_facts_are_not_re_extracted(session, repo, pipeline):
    sync.run_sync(repo, "t", session)
    pipeline["llm"].clear()

    result = sync.run_sync(repo, "t", session)

    assert pipeline["llm"] == [] and result["already_summarized"] == 2


def test_older_facts_version_is_re_extracted(session, repo, pipeline, monkeypatch):
    sync.run_sync(repo, "t", session)
    monkeypatch.setattr(sync, "FACTS_VERSION", summarize.FACTS_VERSION + 1)
    pipeline["llm"].clear()

    sync.run_sync(repo, "t", session)

    assert len(pipeline["llm"]) == 2
