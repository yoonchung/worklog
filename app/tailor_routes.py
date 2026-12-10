"""Pages for tailored resume versions (the pipeline itself is app/tailor.py)."""
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import tailor
from app.database import get_db
from app.dependencies import get_current_user
from app.models import PullRequest, Repository, ResumeBullet, ResumeVersion, User
from app.templating import templates

router = APIRouter()

MIN_JOB_DESCRIPTION_CHARS = 40
MAX_BULLET_CHARS = 400
def _limit_message(key: str | None) -> str | None:
    if key == "running":
        return "Another version is still being written. Wait for it to finish, then regenerate."
    if key == "daily":
        return f"You've reached the limit of {tailor.DAILY_LIMIT} generations in 24 hours. Try again later."
    return None


def _coverage(version: ResumeVersion) -> list[dict]:
    """Each requirement with the positions (1-based) of the bullets covering it."""
    out = []
    for req in version.requirements or []:
        nums = [i + 1 for i, b in enumerate(version.bullets) if (b.requirement or "").lower() == req.lower()]
        out.append({"requirement": req, "bullets": nums})
    return out


def _own_version(db: Session, version_id: int, user: User) -> ResumeVersion:
    version = db.get(ResumeVersion, version_id)
    if not version or version.user_id != user.id:
        raise HTTPException(status_code=404, detail="Version not found")
    return version


def _versions(db: Session, user: User) -> list[ResumeVersion]:
    return (
        db.query(ResumeVersion)
        .filter_by(user_id=user.id)
        .order_by(ResumeVersion.created_at.desc(), ResumeVersion.id.desc())
        .all()
    )


def _tailor_page(request: Request, db: Session, user: User, error: str | None = None, form: dict | None = None,
                 status_code: int = 200):
    return templates.TemplateResponse(
        request,
        "tailor.html",
        {
            "user": user,
            "presets": tailor.PRESETS,
            "versions": _versions(db, user),
            "candidate_count": len(tailor.candidates(db, user.id)),
            "runs_left": max(0, tailor.DAILY_LIMIT - tailor.runs_in_last_day(db, user.id)),
            "daily_limit": tailor.DAILY_LIMIT,
            "error": error,
            "form": form or {"preset": "backend", "title": "", "job_description": ""},
        },
        status_code=status_code,
    )


@router.get("/export")
async def old_export_page():
    # Export (starred summaries) was replaced by tailored versions.
    return RedirectResponse(url="/tailor", status_code=301)


@router.get("/tailor", response_class=HTMLResponse)
def tailor_page(request: Request, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    return _tailor_page(request, db, current_user)


@router.post("/tailor")
def create_version(
    request: Request,
    preset: str = Form("backend"),
    title: str = Form(""),
    job_description: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    form = {"preset": preset, "title": title, "job_description": job_description}
    if preset != "custom" and preset not in tailor.PRESETS:
        return _tailor_page(request, db, current_user, "Choose a role or paste a job description.", form, 400)
    if preset == "custom" and len(job_description.strip()) < MIN_JOB_DESCRIPTION_CHARS:
        return _tailor_page(request, db, current_user,
                            "Paste the job description (at least a few sentences) so the bullets can match it.", form, 400)
    if not tailor.candidates(db, current_user.id):
        return _tailor_page(request, db, current_user,
                            "There's nothing to tailor yet. Connect a repository and sync it first.", form, 400)
    try:
        tailor.check_limits(db, current_user.id)
    except tailor.TailorLimit as e:
        return _tailor_page(request, db, current_user, str(e), form, 429)
    version = tailor.create_version(
        db, current_user.id, title, None if preset == "custom" else preset, job_description
    )
    tailor.record_run(db, current_user.id, version.id)
    tailor.submit(version.id)
    return RedirectResponse(url=f"/tailor/{version.id}", status_code=303)


@router.get("/tailor/{version_id}", response_class=HTMLResponse)
def version_page(
    version_id: int,
    request: Request,
    limit: str | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    version = _own_version(db, version_id, current_user)
    pr_ids = {i for b in version.bullets for i in (b.source_pr_ids or [])}
    sources = {}
    if pr_ids:
        rows = (
            db.query(PullRequest, Repository)
            .join(Repository, PullRequest.repo_id == Repository.id)
            .filter(PullRequest.id.in_(pr_ids), Repository.user_id == current_user.id)
            .all()
        )
        sources = {pr.id: {"repo": repo.full_name, "number": pr.github_pr_number, "title": pr.title} for pr, repo in rows}
    plain_text = "\n".join(f"• {b.text}" for b in version.bullets)
    # "Make these bullets stronger": the tip question of each PR this version
    # used that the user hasn't answered yet (no saved notes).
    used = tailor.source_details(db, current_user.id, sorted(pr_ids))
    questions = [d for d in used if d["tip"] and not d["notes"]]
    return templates.TemplateResponse(
        request,
        "tailor_version.html",
        {
            "user": current_user,
            "version": version,
            "running": tailor.is_active(version),
            "sources": sources,
            "preset_label": tailor.PRESETS[version.preset][0] if version.preset in tailor.PRESETS else None,
            "preset_description": tailor.PRESETS[version.preset][1] if version.preset in tailor.PRESETS else None,
            "plain_text": plain_text,
            "coverage": _coverage(version),
            "questions": questions,
            "edited_count": sum(1 for b in version.bullets if b.text != b.original_text),
            # Set by regenerate's redirect when a limit applied (a fixed key,
            # not free text, so links can't put arbitrary messages on the page).
            "limit_message": _limit_message(limit),
        },
    )


@router.get("/tailor/{version_id}/status")
def version_status(version_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    version = _own_version(db, version_id, current_user)
    status = version.status
    if status == "running" and not tailor.is_active(version):
        status = "error"
    return {"status": status, "error": version.error_message, "bullets": len(version.bullets)}


@router.post("/tailor/{version_id}/regenerate")
def regenerate(version_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    version = _own_version(db, version_id, current_user)
    if not tailor.is_active(version):
        try:
            tailor.check_limits(db, current_user.id)
        except tailor.TailorLimit as e:
            key = "daily" if "limit of" in str(e) else "running"
            return RedirectResponse(url=f"/tailor/{version.id}?limit={key}", status_code=303)
        tailor.mark_running(db, version)
        tailor.record_run(db, current_user.id, version.id)
        tailor.submit(version.id)
    return RedirectResponse(url=f"/tailor/{version.id}", status_code=303)


@router.post("/tailor/{version_id}/delete")
def delete_version(version_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    version = _own_version(db, version_id, current_user)
    db.delete(version)
    db.commit()
    return RedirectResponse(url="/tailor", status_code=303)


# --- editing bullets (step 3) --------------------------------------------------------


class BulletEdit(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_BULLET_CHARS)


def _own_bullet(db: Session, version_id: int, bullet_id: int, user: User) -> tuple[ResumeVersion, ResumeBullet]:
    version = _own_version(db, version_id, user)
    bullet = db.get(ResumeBullet, bullet_id)
    if not bullet or bullet.version_id != version.id:
        raise HTTPException(status_code=404, detail="Bullet not found")
    if tailor.is_active(version):
        raise HTTPException(status_code=409, detail="This version is being regenerated. Wait for it to finish.")
    return version, bullet


def _recheck(db: Session, user: User, bullet: ResumeBullet) -> list[str]:
    """Re-run the numbers/technologies check for a bullet's current text."""
    return tailor.unverified_claims(
        bullet.text,
        tailor.source_details(db, user.id, bullet.source_pr_ids),
        tailor.user_technologies(tailor.candidates(db, user.id)),
    )


def _bullet_json(bullet: ResumeBullet) -> dict:
    return {
        "id": bullet.id,
        "text": bullet.text,
        "edited": bullet.text != bullet.original_text,
        "unverified": bullet.unverified or [],
    }


@router.patch("/tailor/{version_id}/bullets/{bullet_id}")
def edit_bullet(version_id: int, bullet_id: int, body: BulletEdit, db: Session = Depends(get_db),
                current_user: User = Depends(get_current_user)):
    _, bullet = _own_bullet(db, version_id, bullet_id, current_user)
    text = " ".join(body.text.split())
    if not text:
        raise HTTPException(status_code=422, detail="A bullet can't be empty. Delete it instead.")
    if text != bullet.text:
        bullet.text = text
        # The "check these numbers" flags are about what the model wrote; once
        # the user has rewritten the bullet, the numbers are theirs.
        bullet.unverified = [] if text != bullet.original_text else _recheck(db, current_user, bullet)
        db.commit()
    return _bullet_json(bullet)


@router.post("/tailor/{version_id}/bullets/{bullet_id}/reset")
def reset_bullet(version_id: int, bullet_id: int, db: Session = Depends(get_db),
                 current_user: User = Depends(get_current_user)):
    _, bullet = _own_bullet(db, version_id, bullet_id, current_user)
    bullet.text = bullet.original_text
    bullet.unverified = _recheck(db, current_user, bullet)
    db.commit()
    return _bullet_json(bullet)


@router.delete("/tailor/{version_id}/bullets/{bullet_id}")
def delete_bullet(version_id: int, bullet_id: int, db: Session = Depends(get_db),
                  current_user: User = Depends(get_current_user)):
    _, bullet = _own_bullet(db, version_id, bullet_id, current_user)
    db.delete(bullet)
    db.commit()
    return {"deleted": bullet_id}
