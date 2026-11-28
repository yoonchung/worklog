"""Pages for tailored resume versions (the pipeline itself is app/tailor.py)."""
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app import tailor
from app.database import get_db
from app.dependencies import get_current_user
from app.models import PullRequest, Repository, ResumeVersion, User
from app.templating import templates

router = APIRouter()

MIN_JOB_DESCRIPTION_CHARS = 40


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
    version = tailor.create_version(
        db, current_user.id, title, None if preset == "custom" else preset, job_description
    )
    tailor.submit(version.id)
    return RedirectResponse(url=f"/tailor/{version.id}", status_code=303)


@router.get("/tailor/{version_id}", response_class=HTMLResponse)
def version_page(
    version_id: int,
    request: Request,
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
    return templates.TemplateResponse(
        request,
        "tailor_version.html",
        {
            "user": current_user,
            "version": version,
            "running": tailor.is_active(version),
            "sources": sources,
            "preset_label": tailor.PRESETS[version.preset][0] if version.preset in tailor.PRESETS else None,
            "plain_text": plain_text,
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
        tailor.mark_running(db, version)
        tailor.submit(version.id)
    return RedirectResponse(url=f"/tailor/{version.id}", status_code=303)


@router.post("/tailor/{version_id}/delete")
def delete_version(version_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    version = _own_version(db, version_id, current_user)
    db.delete(version)
    db.commit()
    return RedirectResponse(url="/tailor", status_code=303)
