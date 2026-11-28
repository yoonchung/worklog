import logging
import time

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from app.templating import templates
from sqlalchemy.orm import Session, joinedload
from starlette.concurrency import run_in_threadpool

from app.auth import get_access_token, install_url
from app.database import get_db
from app.dependencies import get_current_user
from app.models import Repository, User
from app.models.sync_log import SyncLog
from app import sync_jobs
from app.sync import seconds_until_sync_allowed

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/repos")
GITHUB_API = "https://api.github.com"
MAX_ACCESSIBLE_REPOS = 1000  # safety cap on pagination
# Listing the repos shared with the App takes 2+ GitHub API calls (~0.5 s),
# so the Repositories page caches it per user for a few minutes.
ACCESSIBLE_CACHE_SECONDS = 300
_accessible_cache: dict[int, tuple[float, list[str]]] = {}


async def _cached_accessible_repos(user_id: int, access_token: str, refresh: bool = False) -> list[str] | None:
    now = time.monotonic()
    hit = _accessible_cache.get(user_id)
    if hit and not refresh and hit[0] > now:
        return hit[1]
    names = await _list_accessible_repos(access_token)
    if names is None:  # couldn't list: don't cache, try again next load
        _accessible_cache.pop(user_id, None)
    else:
        _accessible_cache[user_id] = (now + ACCESSIBLE_CACHE_SECONDS, names)
    return names


def _validate_full_name(full_name: str) -> str:
    full_name = full_name.strip()
    if full_name.count("/") != 1:
        raise HTTPException(status_code=400, detail="Repository must be in 'owner/repo' format")
    owner, repo = full_name.split("/")
    if not owner or not repo:
        raise HTTPException(status_code=400, detail="Owner and repository name must not be empty")
    if len(owner) > 100 or len(repo) > 100:
        raise HTTPException(status_code=400, detail="Owner or repository name is too long")
    return full_name


def _gh_headers(access_token: str) -> dict:
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/vnd.github+json",
    }


async def _list_accessible_repos(access_token: str) -> list[str] | None:
    """Full names of the repos the user has given the WorkLog GitHub App.

    Returns None if the list can't be fetched (e.g. a token from the old
    OAuth App, which can't call the installations API), so the page can fall
    back to typing owner/repo.
    """
    names: list[str] = []
    try:
        async with httpx.AsyncClient(headers=_gh_headers(access_token), timeout=10.0) as client:
            resp = await client.get(f"{GITHUB_API}/user/installations", params={"per_page": 100})
            if resp.status_code != 200:
                logger.info("Could not list GitHub App installations: HTTP %d", resp.status_code)
                return None
            for inst in resp.json().get("installations", []):
                page = 1
                while len(names) < MAX_ACCESSIBLE_REPOS:
                    r = await client.get(
                        f"{GITHUB_API}/user/installations/{inst['id']}/repositories",
                        params={"per_page": 100, "page": page},
                    )
                    if r.status_code != 200:
                        logger.info("Could not list repos for installation %s: HTTP %d", inst["id"], r.status_code)
                        break
                    batch = r.json().get("repositories", [])
                    names.extend(repo["full_name"] for repo in batch)
                    if len(batch) < 100:
                        break
                    page += 1
    except httpx.HTTPError as e:
        logger.warning("Failed to list accessible repos: %s", e)
        return None
    return sorted(set(names), key=str.lower)


async def _fetch_github_repo(full_name: str, access_token: str) -> dict:
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{GITHUB_API}/repos/{full_name}",
            headers=_gh_headers(access_token),
            timeout=10.0,
        )
    if resp.status_code == 404:
        hint = f" Give WorkLog access to it at {install_url()}" if install_url() else ""
        raise HTTPException(
            status_code=404,
            detail=f"Repository '{full_name}' not found, or WorkLog doesn't have access to it.{hint}",
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=502, detail="Failed to verify repository on GitHub")
    return resp.json()


@router.get("", response_class=HTMLResponse)
async def list_repos(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    repos = db.query(Repository).filter_by(user_id=current_user.id).all()
    sync_logs = (
        db.query(SyncLog)
        .join(Repository, SyncLog.repo_id == Repository.id)
        .filter(Repository.user_id == current_user.id)
        .options(joinedload(SyncLog.repository))
        .order_by(SyncLog.synced_at.desc())
        .limit(20)
        .all()
    )
    access_token = await run_in_threadpool(get_access_token, current_user, db)
    # GitHub sends users back with ?installation_id=…&setup_action=… after
    # they change which repos the App can read: refresh instead of serving
    # the cached list.
    changed_access = "installation_id" in request.query_params or "setup_action" in request.query_params
    accessible = await _cached_accessible_repos(current_user.id, access_token, refresh=changed_access)
    connected = {r.full_name.lower() for r in repos}
    available = [n for n in accessible if n.lower() not in connected] if accessible is not None else None
    # Connected repos the App can't read (e.g. connected before the switch to
    # the GitHub App, or later removed from the installation). Syncing them
    # would fail, so the page flags them. Empty if the list couldn't be fetched.
    accessible_lower = {n.lower() for n in accessible or []}
    no_access_ids = (
        {r.id for r in repos if r.full_name.lower() not in accessible_lower}
        if accessible is not None
        else set()
    )
    running_ids = [r.id for r in repos if sync_jobs.is_active(sync_jobs.latest_log(db, r.id))]
    return templates.TemplateResponse(
        request,
        "repos.html",
        {
            "repos": repos,
            "running_ids": running_ids,
            "user": current_user,
            "sync_logs": sync_logs,
            "no_access_ids": no_access_ids,
            # None = couldn't list (fall back to a text box); [] = nothing left to add
            "available_repos": available,
            "has_any_access": bool(accessible),
            "install_url": install_url(),
        },
    )


@router.post("", response_class=RedirectResponse)
async def add_repo(
    full_name: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    full_name = _validate_full_name(full_name)

    existing = db.query(Repository).filter_by(user_id=current_user.id, full_name=full_name).first()
    if existing:
        raise HTTPException(status_code=409, detail=f"Repository '{full_name}' is already connected")

    access_token = await run_in_threadpool(get_access_token, current_user, db)
    github_repo = await _fetch_github_repo(full_name, access_token)

    repo = Repository(
        user_id=current_user.id,
        github_repo_id=github_repo["id"],
        full_name=github_repo["full_name"],
    )
    db.add(repo)
    db.commit()

    return RedirectResponse(url="/repos", status_code=303)


@router.post("/{repo_id}/delete", response_class=RedirectResponse)
async def delete_repo_form(
    repo_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    repo = db.get(Repository, repo_id)
    if not repo or repo.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Repository not found")
    db.delete(repo)
    db.commit()
    return RedirectResponse(url="/repos", status_code=303)


def _log_status(log) -> dict:
    """What the page needs to show a sync's progress or result."""
    if log is None:
        return {"status": "never"}
    stale = log.status == "running" and not sync_jobs.is_active(log)
    return {
        "status": "error" if stale else log.status,
        "log_id": log.id,
        "started_at": log.synced_at.isoformat() if log.synced_at else None,
        "finished_at": log.finished_at.isoformat() if log.finished_at else None,
        "synced": log.prs_synced,
        "skipped": log.prs_skipped,
        "total": log.prs_total,  # PRs this run had to summarize; None until known
        "error": "Sync stopped responding. Try again." if stale else log.error_message,
    }


def _own_repo(db: Session, repo_id: int, user: User) -> Repository:
    repo = db.get(Repository, repo_id)
    if not repo or repo.user_id != user.id:
        raise HTTPException(status_code=404, detail="Repository not found")
    return repo


@router.post("/{repo_id}/sync")
def sync_repo(
    repo_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Start a background sync; the page then polls /sync-status."""
    repo = _own_repo(db, repo_id, current_user)

    remaining = seconds_until_sync_allowed(repo)
    if remaining is not None:
        mins, secs = divmod(remaining, 60)
        raise HTTPException(
            status_code=429,
            detail=f"Synced too recently. Try again in {mins}m {secs}s.",
        )

    # Fail fast with a sign-in prompt instead of a failed background job.
    get_access_token(current_user, db)

    try:
        log = sync_jobs.start_sync(db, repo.id)
    except sync_jobs.SyncAlreadyRunning as e:
        return JSONResponse(status_code=409, content={"detail": "Already syncing", **_log_status(e.log)})
    sync_jobs.submit(log.id)
    return JSONResponse(status_code=202, content=_log_status(log))


@router.get("/{repo_id}/sync-status")
def sync_status(
    repo_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    repo = _own_repo(db, repo_id, current_user)
    return _log_status(sync_jobs.latest_log(db, repo.id))


@router.delete("/{repo_id}")
async def delete_repo(
    repo_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    repo = db.get(Repository, repo_id)
    if not repo or repo.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Repository not found")
    db.delete(repo)
    db.commit()
    return {"detail": "Repository disconnected"}
