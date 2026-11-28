"""Tests for the shared app layout and the signed-in pages' content."""
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.auth as auth
import app.repos as repos
from app.database import get_db
from app.main import app
from app.models import Base, PullRequest, Repository, Summary, User
from app.templating import templates


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


@pytest.fixture
def user(db):
    u = User(github_id=1, github_username="me")
    auth.apply_token_response(u, {"access_token": "t"})
    db.add(u)
    db.commit()
    return u


@pytest.fixture
def client(db, user, monkeypatch):
    async def no_listing(token):
        return None

    monkeypatch.setattr(repos, "_list_accessible_repos", no_listing)
    app.dependency_overrides[get_db] = lambda: db
    c = TestClient(app, follow_redirects=False)
    c.cookies.set("session", auth.create_session_cookie(user.id))
    yield c
    app.dependency_overrides.clear()


def add_summary(db, user, number=7, starred=False, merged=datetime(2025, 3, 4, tzinfo=UTC)):
    repo = db.query(Repository).filter_by(user_id=user.id).first()
    if repo is None:
        repo = Repository(user_id=user.id, github_repo_id=1, full_name="me/proj")
        db.add(repo)
        db.flush()
    pr = PullRequest(repo_id=repo.id, github_pr_number=number, title=f"PR {number}", merged_at=merged)
    db.add(pr)
    db.flush()
    db.add(Summary(pull_request_id=pr.id, summary_text=f"did {number}", is_resume_worthy=starred,
                   generated_at=datetime(2026, 11, 27, tzinfo=UTC)))
    db.commit()


def test_stylesheet_is_served_and_linked_with_version(client):
    css = client.get("/static/app.css")
    assert css.status_code == 200 and "--accent" in css.text
    v = templates.env.globals["css_version"]
    assert len(v) == 10
    for path in ("/", "/privacy", "/repos", "/summaries", "/export", "/account"):
        if path == "/":
            client.cookies.clear()
        html = client.get(path).text
        assert f'href="/static/app.css?v={v}"' in html, path
        client.cookies.set("session", auth.create_session_cookie(1))


@pytest.mark.parametrize("path", ["/repos", "/summaries", "/export", "/account"])
def test_app_pages_share_header_with_user_and_logout(client, path):
    html = client.get(path).text
    assert 'class="brand"' in html
    assert '<span class="username">me</span>' in html
    assert 'action="/auth/logout"' in html


def test_new_user_sees_onboarding_steps(client):
    html = client.get("/repos").text
    assert "Welcome, me" in html
    assert "Choose which repositories WorkLog can read" in html
    assert "Connect a repository" in html


def test_summaries_show_merge_date_and_pr_link(client, db, user):
    add_summary(db, user, number=7)
    html = client.get("/summaries").text
    assert "merged Mar 4, 2025" in html
    assert "Nov 27, 2026" not in html  # not the generation date
    assert 'href="https://github.com/me/proj/pull/7"' in html


def test_summaries_filter_counts(client, db, user):
    add_summary(db, user, number=1, starred=True)
    add_summary(db, user, number=2)
    add_summary(db, user, number=3)
    html = client.get("/summaries").text
    assert 'data-filter="all"' in html and "All <span class=\"muted\">3</span>" in html
    assert '<span class="muted" id="starredCount">1</span>' in html


def test_summaries_empty_state_links_to_repos(client):
    html = client.get("/summaries").text
    assert "No summaries yet" in html and 'href="/repos"' in html


def test_export_empty_state_links_to_summaries(client):
    html = client.get("/export").text
    assert "Nothing to export yet" in html and 'href="/summaries"' in html


def test_export_lists_starred_bullets(client, db, user):
    add_summary(db, user, number=1, starred=True)
    add_summary(db, user, number=2)
    html = client.get("/export").text
    assert "did 1" in html and "did 2" not in html
    assert 'id="polishBtn"' in html and 'id="polishError"' in html


def test_summaries_ordered_by_merge_date_newest_first(client, db, user):
    # saved in this order on purpose: DB order != merge order
    add_summary(db, user, number=19, merged=datetime(2026, 11, 27, tzinfo=UTC))
    add_summary(db, user, number=18, merged=datetime(2026, 10, 5, tzinfo=UTC))
    add_summary(db, user, number=26, merged=datetime(2026, 11, 28, tzinfo=UTC))
    html = client.get("/summaries").text
    positions = [html.index(f"/pull/{n}\"") for n in (26, 19, 18)]
    assert positions == sorted(positions)


def test_summary_shows_ai_tip_separately_and_notes_autosave(client, db, user):
    add_summary(db, user, number=1)
    s = db.query(Summary).one()
    s.ai_tip = "What scale did this handle?"
    db.commit()

    html = client.get("/summaries").text

    assert '<span class="ai-tip-label">AI tip</span> What scale did this handle?' in html
    assert "Your notes" in html
    assert "Save</button>" not in html  # autosave; no Save button
    assert 'data-id="' in html


def test_summary_without_tip_shows_no_tip(client, db, user):
    add_summary(db, user, number=1)
    assert '<span class="ai-tip-label">' not in client.get("/summaries").text


def test_notes_patch_saves_user_notes(client, db, user):
    add_summary(db, user, number=1)
    sid = db.query(Summary).one().id
    resp = client.patch(f"/summaries/{sid}", json={"user_notes": "Cut load time 10x"})
    assert resp.status_code == 200
    db.expire_all()
    assert db.get(Summary, sid).user_notes == "Cut load time 10x"


def test_summary_card_shows_extracted_facts(client, db, user):
    add_summary(db, user, number=1)
    s = db.query(Summary).one()
    s.facts = {"work_type": "performance", "technologies": ["FastAPI", "Redis"], "impact": "Load time 10 min to 20 s", "scale": ""}
    db.commit()

    html = client.get("/summaries").text

    assert '<span class="chip chip-type">performance</span>' in html
    assert '<span class="chip">FastAPI</span><span class="chip">Redis</span>' in html
    assert "<strong>Impact:</strong> Load time 10 min to 20 s" in html
    assert "<strong>Scale:</strong>" not in html
