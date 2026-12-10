"""Tests for the Tailor and Work history pages (app/tailor_routes.py, app/summaries.py)."""
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.auth as auth
import app.database as database
import app.tailor as tailor
import summarize
from app.database import get_db
from app.main import app
from app.models import Base, PullRequest, Repository, ResumeBullet, ResumeVersion, Summary, User


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    s = factory()
    yield s
    s.close()


@pytest.fixture
def user(db):
    u = User(github_id=1, github_username="me")
    auth.apply_token_response(u, {"access_token": "t"})
    db.add(u)
    db.flush()
    db.add(Repository(user_id=u.id, github_repo_id=1, full_name="me/proj"))
    db.commit()
    return u


@pytest.fixture
def submitted(monkeypatch):
    jobs = []
    monkeypatch.setattr(tailor, "submit", lambda vid: jobs.append(vid))
    return jobs


@pytest.fixture
def client(db, user, submitted):
    app.dependency_overrides[get_db] = lambda: db
    c = TestClient(app, follow_redirects=False)
    c.cookies.set("session", auth.create_session_cookie(user.id))
    yield c
    app.dependency_overrides.clear()


def add_pr(db, user, n, *, with_facts=True, excluded=False, notes=None, saved=False):
    repo = db.query(Repository).filter_by(user_id=user.id).first()
    pr = PullRequest(repo_id=repo.id, github_pr_number=n, title=f"PR {n}", merged_at=datetime(2026, 3, n, tzinfo=UTC))
    db.add(pr)
    db.flush()
    s = Summary(pull_request_id=pr.id, summary_text=f"Did {n}", is_resume_worthy=True, excluded=excluded,
                facts={"work_type": "feature", "technologies": ["Go"], "one_liner": f"thing {n}"} if with_facts else None,
                facts_version=summarize.FACTS_VERSION if with_facts else None, user_notes=notes,
                notes_updated_at=datetime.now(UTC) if saved else None)
    db.add(s)
    db.commit()
    return pr, s


def add_version(db, user, *, status="success", bullets=(), preset="backend", jd=None):
    v = ResumeVersion(user_id=user.id, title="Backend", preset=preset, job_description=jd, status=status)
    db.add(v)
    db.flush()
    for i, (text, sources, unverified) in enumerate(bullets):
        db.add(ResumeBullet(version_id=v.id, position=i, text=text, original_text=text,
                            source_pr_ids=sources, unverified=unverified))
    db.commit()
    return v


# --- redirects & nav ------------------------------------------------------------


def test_old_pages_redirect(client):
    assert client.get("/summaries").headers["location"] == "/history"
    assert client.get("/export").headers["location"] == "/tailor"


def test_nav_has_new_sections(client):
    html = client.get("/tailor").text
    for href, label in (("/repos", "Repositories"), ("/history", "Work history"), ("/tailor", "Tailor"), ("/account", "Account")):
        assert f'href="{href}"' in html and f">{label}</a>" in html
    assert '<a href="/tailor" aria-current="page">' in html


# --- Tailor page ------------------------------------------------------------------


def test_tailor_page_without_prs_points_to_repos(client):
    html = client.get("/tailor").text
    assert "Nothing to tailor yet" in html and 'action="/tailor"' not in html


def test_tailor_page_shows_roles_and_count(client, db, user):
    add_pr(db, user, 1)
    add_pr(db, user, 2, excluded=True)
    html = client.get("/tailor").text
    for key in ("backend", "frontend", "fullstack", "platform", "custom"):
        assert f'value="{key}"' in html
    assert "Uses 1 synced PR · 20 of 20 generations left today." in html


def test_create_with_preset_starts_job(client, db, user, submitted):
    add_pr(db, user, 1)
    resp = client.post("/tailor", data={"preset": "frontend", "title": "", "job_description": ""})
    v = db.query(ResumeVersion).one()
    assert resp.status_code == 303 and resp.headers["location"] == f"/tailor/{v.id}"
    assert (v.title, v.preset, v.status) == ("Frontend", "frontend", "running")
    assert submitted == [v.id]


def test_create_with_job_description(client, db, user, submitted):
    add_pr(db, user, 1)
    jd = "Senior Backend Engineer, Payments\nDesign reliable APIs, PostgreSQL, background jobs, OAuth."
    client.post("/tailor", data={"preset": "custom", "title": "Stripe", "job_description": jd})
    v = db.query(ResumeVersion).one()
    assert (v.title, v.preset, v.job_description) == ("Stripe", None, jd)


@pytest.mark.parametrize("data, message", [
    ({"preset": "custom", "job_description": "too short"}, "Paste the job description"),
    ({"preset": "bogus"}, "Choose a role"),
])
def test_create_validation(client, db, user, submitted, data, message):
    add_pr(db, user, 1)
    resp = client.post("/tailor", data=data)
    assert resp.status_code == 400 and message in resp.text
    assert db.query(ResumeVersion).count() == 0 and submitted == []


def test_create_without_prs_is_refused(client, db, submitted):
    resp = client.post("/tailor", data={"preset": "backend"})
    assert resp.status_code == 400 and db.query(ResumeVersion).count() == 0


def test_saved_versions_listed(client, db, user):
    add_version(db, user, bullets=[("Built X", [1], [])])
    html = client.get("/tailor").text
    assert 'href="/tailor/' in html and '<span class="badge badge-success">success</span>' in html


# --- version page -------------------------------------------------------------------


def test_version_page_shows_bullets_sources_placeholders_and_checks(client, db, user):
    pr, _ = add_pr(db, user, 7)
    v = add_version(db, user, bullets=[
        ("Cut costs by [X%] with <b>caching</b>", [pr.id], []),
        ("Fixed HTTP 504 errors", [pr.id, 999], ["504"]),
    ])
    html = client.get(f"/tailor/{v.id}").text
    assert 'Cut costs by <mark class="placeholder">[X%]</mark> with &lt;b&gt;caching&lt;/b&gt;' in html
    assert 'href="https://github.com/me/proj/pull/7"' in html and ">me/proj#7</a>" in html
    assert "a PR that's no longer connected" in html
    assert 'Check: "504" isn\'t in the source PRs or your notes.' in html
    assert "• Cut costs by [X%] with <b>caching</b>\n• Fixed HTTP 504 errors" not in html  # copy text is escaped
    assert "Copy all" in html and 'action="/tailor/' in html


def test_version_page_while_running_polls(client, db, user):
    v = add_version(db, user, status="running")
    html = client.get(f"/tailor/{v.id}").text
    assert "Picking your most relevant PRs" in html and f'fetch("/tailor/{v.id}/status")' in html
    assert f'action="/tailor/{v.id}/regenerate"' not in html  # no regenerating while writing


def test_version_page_error_shows_reason(client, db, user):
    v = add_version(db, user, status="error")
    v.error_message = "Local LLM server at x is not reachable."
    db.commit()
    assert "is not reachable" in client.get(f"/tailor/{v.id}").text


def test_status_endpoint(client, db, user):
    v = add_version(db, user, status="running")
    assert client.get(f"/tailor/{v.id}/status").json() == {"status": "running", "error": None, "bullets": 0}


def test_regenerate_and_delete(client, db, user, submitted):
    pr, _ = add_pr(db, user, 1)
    v = add_version(db, user, bullets=[("x", [pr.id], [])])
    assert client.post(f"/tailor/{v.id}/regenerate").status_code == 303
    db.expire_all()
    assert db.get(ResumeVersion, v.id).status == "running" and submitted == [v.id]
    client.post(f"/tailor/{v.id}/regenerate")  # already running: not submitted twice
    assert submitted == [v.id]
    assert client.post(f"/tailor/{v.id}/delete").headers["location"] == "/tailor"
    assert db.query(ResumeVersion).count() == 0 and db.query(ResumeBullet).count() == 0


def test_other_users_versions_are_hidden(client, db):
    other = User(github_id=2, github_username="other", access_token="x")
    db.add(other)
    db.commit()
    v = add_version(db, other)
    for method, path in (("get", f"/tailor/{v.id}"), ("get", f"/tailor/{v.id}/status"),
                         ("post", f"/tailor/{v.id}/regenerate"), ("post", f"/tailor/{v.id}/delete")):
        assert getattr(client, method)(path).status_code == 404, path
    assert db.query(ResumeVersion).count() == 1


# --- Work history -------------------------------------------------------------------


def test_history_has_exclude_not_stars(client, db, user):
    add_pr(db, user, 1)
    add_pr(db, user, 2, excluded=True)
    html = client.get("/history").text
    assert "Work history" in html
    assert ">Exclude</button>" in html and ">Excluded</button>" in html
    assert "Resume worthy" not in html and "Starred" not in html


def test_exclude_patch(client, db, user):
    _, s = add_pr(db, user, 1)
    assert client.patch(f"/summaries/{s.id}", json={"excluded": True}).status_code == 200
    db.expire_all()
    assert db.get(Summary, s.id).excluded is True


def test_saving_notes_marks_them_as_the_users(client, db, user):
    _, s = add_pr(db, user, 1, notes="AI coaching from an older version")
    assert "isn't used for tailoring" in client.get("/history").text
    client.patch(f"/summaries/{s.id}", json={"user_notes": "Cut p95 latency 40%"})
    db.expire_all()
    s = db.get(Summary, s.id)
    assert s.user_notes == "Cut p95 latency 40%" and s.notes_updated_at is not None
    assert "isn't used for tailoring" not in client.get("/history").text


def test_history_flags_prs_without_facts(client, db, user):
    add_pr(db, user, 1, with_facts=False)
    assert "Not used for tailoring yet" in client.get("/history").text


# --- rate limits ----------------------------------------------------------------------


def test_one_generation_at_a_time(client, db, user, submitted):
    add_pr(db, user, 1)
    add_version(db, user, status="running")  # still being written
    resp = client.post("/tailor", data={"preset": "backend"})
    assert resp.status_code == 429 and "still being written" in resp.text
    assert submitted == []


def test_daily_limit_counts_runs_including_deleted_versions(client, db, user, submitted, monkeypatch):
    from app.models import TailorRun

    monkeypatch.setattr(tailor, "DAILY_LIMIT", 2)
    add_pr(db, user, 1)
    for _ in range(2):
        assert client.post("/tailor", data={"preset": "backend"}).status_code == 303
        db.query(ResumeVersion).update({"status": "success"})  # pretend the job finished
        db.commit()
    assert db.query(TailorRun).count() == 2
    for v in db.query(ResumeVersion).all():
        client.post(f"/tailor/{v.id}/delete")  # deleting doesn't give runs back
    resp = client.post("/tailor", data={"preset": "backend"})
    assert resp.status_code == 429 and "limit of 2 generations in 24 hours" in resp.text
    assert len(submitted) == 2


def test_old_runs_dont_count(client, db, user, submitted, monkeypatch):
    from datetime import timedelta

    from app.models import TailorRun

    monkeypatch.setattr(tailor, "DAILY_LIMIT", 1)
    add_pr(db, user, 1)
    db.add(TailorRun(user_id=user.id, created_at=datetime.now(UTC) - timedelta(hours=25)))
    db.commit()
    assert client.post("/tailor", data={"preset": "backend"}).status_code == 303


def test_regenerate_respects_daily_limit(client, db, user, submitted, monkeypatch):
    monkeypatch.setattr(tailor, "DAILY_LIMIT", 0)
    pr, _ = add_pr(db, user, 1)
    v = add_version(db, user, bullets=[("x", [pr.id], [])])
    resp = client.post(f"/tailor/{v.id}/regenerate")
    assert resp.headers["location"] == f"/tailor/{v.id}?limit=daily" and submitted == []
    db.expire_all()
    assert db.get(ResumeVersion, v.id).status == "success"  # untouched
    assert "limit of 0 generations" in client.get(f"/tailor/{v.id}?limit=daily").text


def test_limit_param_only_shows_known_messages(client, db, user):
    v = add_version(db, user)
    html = client.get(f"/tailor/{v.id}?limit=<script>hi</script>").text
    assert "<script>hi" not in html and "notice-warn" not in html


# --- coverage --------------------------------------------------------------------------


def test_version_page_shows_requirement_coverage(client, db, user):
    pr, _ = add_pr(db, user, 7)
    v = add_version(db, user, bullets=[("Built React UI", [pr.id], []), ("Shipped API", [pr.id], [])])
    v.requirements = ["React frontend", "FastAPI services", "Mentoring"]
    v.bullets[0].requirement = "React frontend"
    v.bullets[1].requirement = "react frontend"
    db.commit()

    html = client.get(f"/tailor/{v.id}").text

    assert "What the role asks for" in html and "1 of 3 covered by these bullets" in html
    assert "bullet 1, 2" in html
    assert html.count("not covered by these bullets") == 2
    assert '<span class="req-tag">React frontend</span>' in html


def test_version_without_requirements_has_no_coverage_box(client, db, user):
    pr, _ = add_pr(db, user, 7)
    v = add_version(db, user, bullets=[("x", [pr.id], [])])
    assert "What the role asks for" not in client.get(f"/tailor/{v.id}").text



# --- step 3: editing bullets ------------------------------------------------------------


def test_edit_bullet_saves_and_clears_number_check(client, db, user):
    pr, _ = add_pr(db, user, 7)
    v = add_version(db, user, bullets=[("Fixed 504 errors", [pr.id], ["504"])])
    bid = v.bullets[0].id

    resp = client.patch(f"/tailor/{v.id}/bullets/{bid}", json={"text": "  Cut sync time   from 9 min to 40 s  "})

    assert resp.status_code == 200
    assert resp.json() == {"id": bid, "text": "Cut sync time from 9 min to 40 s", "edited": True, "unverified": []}
    db.expire_all()
    b = db.get(ResumeBullet, bid)
    assert b.text == "Cut sync time from 9 min to 40 s" and b.original_text == "Fixed 504 errors"


def test_reset_restores_ai_text_and_rechecks_numbers(client, db, user):
    pr, _ = add_pr(db, user, 7)
    v = add_version(db, user, bullets=[("Fixed 504 errors", [pr.id], ["504"])])
    bid = v.bullets[0].id
    client.patch(f"/tailor/{v.id}/bullets/{bid}", json={"text": "My own words"})

    resp = client.post(f"/tailor/{v.id}/bullets/{bid}/reset")

    assert resp.json() == {"id": bid, "text": "Fixed 504 errors", "edited": False, "unverified": ["504"]}


def test_editing_back_to_original_counts_as_unedited(client, db, user):
    pr, _ = add_pr(db, user, 7)
    v = add_version(db, user, bullets=[("Built thing 7", [pr.id], [])])
    bid = v.bullets[0].id
    client.patch(f"/tailor/{v.id}/bullets/{bid}", json={"text": "Changed"})
    assert client.patch(f"/tailor/{v.id}/bullets/{bid}", json={"text": "Built thing 7"}).json()["edited"] is False


@pytest.mark.parametrize("payload", [{"text": ""}, {"text": "   "}, {"text": "x" * 401}, {}])
def test_edit_rejects_empty_or_too_long(client, db, user, payload):
    pr, _ = add_pr(db, user, 7)
    v = add_version(db, user, bullets=[("Built thing 7", [pr.id], [])])
    assert client.patch(f"/tailor/{v.id}/bullets/{v.bullets[0].id}", json=payload).status_code == 422
    db.expire_all()
    assert db.get(ResumeBullet, v.bullets[0].id).text == "Built thing 7"


def test_delete_bullet(client, db, user):
    pr, _ = add_pr(db, user, 7)
    v = add_version(db, user, bullets=[("one", [pr.id], []), ("two", [pr.id], [])])
    first = v.bullets[0].id
    assert client.delete(f"/tailor/{v.id}/bullets/{first}").json() == {"deleted": first}
    db.expire_all()
    assert [b.text for b in db.get(ResumeVersion, v.id).bullets] == ["two"]


def test_bullet_endpoints_check_ownership_and_running(client, db, user):
    pr, _ = add_pr(db, user, 7)
    mine = add_version(db, user, bullets=[("mine", [pr.id], [])])
    other = User(github_id=2, github_username="other", access_token="x")
    db.add(other)
    db.commit()
    theirs = add_version(db, other, bullets=[("theirs", [], [])])
    tid = theirs.bullets[0].id
    assert client.patch(f"/tailor/{theirs.id}/bullets/{tid}", json={"text": "hacked"}).status_code == 404
    assert client.delete(f"/tailor/{theirs.id}/bullets/{tid}").status_code == 404
    # a bullet id from another version, under my version's URL
    assert client.patch(f"/tailor/{mine.id}/bullets/{tid}", json={"text": "hacked"}).status_code == 404
    mine.status = "running"
    db.commit()
    assert client.patch(f"/tailor/{mine.id}/bullets/{mine.bullets[0].id}", json={"text": "x"}).status_code == 409


def test_version_page_has_editing_controls_and_edited_state(client, db, user):
    pr, _ = add_pr(db, user, 7)
    v = add_version(db, user, bullets=[("Built thing 7", [pr.id], [])])
    client.patch(f"/tailor/{v.id}/bullets/{v.bullets[0].id}", json={"text": "Edited by me"})
    html = client.get(f"/tailor/{v.id}").text
    assert f"startEdit({v.bullets[0].id})" in html and f"deleteBullet({v.bullets[0].id})" in html
    assert "Reset to AI version" in html and 'data-edited="1"' in html  # regenerate warns before replacing edits


def test_job_description_shown_at_top(client, db, user):
    v = add_version(db, user, preset=None, jd="Senior Fullstack Engineer at Headway\nReact, FastAPI, Postgres")
    html = client.get(f"/tailor/{v.id}").text
    assert html.index("Job description") < html.index("What the role asks for") if "What the role asks for" in html else True
    assert "Senior Fullstack Engineer at Headway" in html and "Show the full job description" in html


def test_preset_role_description_shown_at_top(client, db, user):
    v = add_version(db, user, preset="frontend")
    html = client.get(f"/tailor/{v.id}").text
    assert "Frontend: Frontend engineer: user interfaces" in html


def test_strengthen_panel_lists_unanswered_tips_for_used_prs(client, db, user):
    used, s_used = add_pr(db, user, 7)
    answered, s_answered = add_pr(db, user, 8, notes="Cut costs 30%", saved=True)
    unused, s_unused = add_pr(db, user, 9)
    for s in (s_used, s_answered, s_unused):
        s.ai_tip = f"How many users did PR {s.pull_request.github_pr_number} help?"
    db.commit()
    v = add_version(db, user, bullets=[("a", [used.id, answered.id], [])])

    html = client.get(f"/tailor/{v.id}").text

    assert "Make these bullets stronger" in html
    assert "How many users did PR 7 help?" in html
    assert "PR 8 help" not in html  # already answered
    assert "PR 9 help" not in html  # not used in this version
    assert f'data-summary="{s_used.id}"' in html and "Regenerate with my answers" in html


def test_no_strengthen_panel_without_open_questions(client, db, user):
    pr, _ = add_pr(db, user, 7)
    v = add_version(db, user, bullets=[("a", [pr.id], [])])
    assert "<h2>Make these bullets stronger</h2>" not in client.get(f"/tailor/{v.id}").text


def test_reset_rechecks_technologies(client, db, user):
    pr, _ = add_pr(db, user, 7)  # facts: technologies ["Go"], one_liner "thing 7"
    v = add_version(db, user, bullets=[("Built a React UI for thing 7", [pr.id], ["React"])])
    bid = v.bullets[0].id
    assert client.patch(f"/tailor/{v.id}/bullets/{bid}", json={"text": "Built thing 7"}).json()["unverified"] == []
    resp = client.post(f"/tailor/{v.id}/bullets/{bid}/reset")
    assert resp.json()["unverified"] == ["React"]
    assert 'Check: "React" isn\'t in the source PRs or your notes.' in client.get(f"/tailor/{v.id}").text
