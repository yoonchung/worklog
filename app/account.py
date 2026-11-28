"""Account page and self-serve account deletion."""
import logging

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from app.templating import templates
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.auth import (
    GitHubAuthExpired,
    clear_session_cookie,
    get_access_token,
    install_url,
    revoke_github_authorization,
)
from app.database import get_db
from app.dependencies import get_current_user
from app.models import PullRequest, Repository, ResumeVersion, Summary, User

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/account")

GITHUB_INSTALLATIONS_URL = "https://github.com/settings/installations"


def _counts(db: Session, user_id: int) -> dict:
    repos = db.query(func.count(Repository.id)).filter(Repository.user_id == user_id).scalar()
    summaries = (
        db.query(func.count(Summary.id))
        .join(PullRequest, Summary.pull_request_id == PullRequest.id)
        .join(Repository, PullRequest.repo_id == Repository.id)
        .filter(Repository.user_id == user_id)
        .scalar()
    )
    versions = db.query(func.count(ResumeVersion.id)).filter(ResumeVersion.user_id == user_id).scalar()
    return {"repo_count": repos, "summary_count": summaries, "version_count": versions}


def _render(request: Request, db: Session, user: User, error: str | None = None, status_code: int = 200):
    return templates.TemplateResponse(
        request,
        "account.html",
        {"user": user, "error": error, "install_url": install_url(), **_counts(db, user.id)},
        status_code=status_code,
    )


@router.get("", response_class=HTMLResponse)
def account_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return _render(request, db, current_user)


@router.post("/delete")
def delete_account(
    request: Request,
    confirm_username: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Delete the signed-in user's account and everything WorkLog stored for it.

    1. Revoke WorkLog's GitHub authorization (all of the user's tokens).
    2. Delete the user row; repositories, pull requests, summaries, notes and
       sync history go with it (ON DELETE CASCADE + ORM cascades).
    3. Clear the session cookie and show the landing page with a notice.

    A failed revoke doesn't block deletion: the encrypted tokens are deleted
    with the account either way, and the notice tells the user to remove the
    app on GitHub. (POST + SameSite=Lax session cookie: another site can't
    trigger this; typing the username guards against misclicks.)
    """
    if confirm_username.strip().lower() != current_user.github_username.lower():
        return _render(
            request,
            db,
            current_user,
            error=f"Type your GitHub username, {current_user.github_username}, to confirm.",
            status_code=400,
        )

    try:
        token = get_access_token(current_user, db)
    except GitHubAuthExpired:
        token = None  # authorization already expired or revoked; nothing to revoke
    revoked = revoke_github_authorization(token) if token else True

    user_id = current_user.id
    db.delete(current_user)
    db.commit()
    logger.info("Deleted account %d (GitHub authorization revoked: %s)", user_id, revoked)

    response = RedirectResponse(url="/?account_deleted=1" + ("" if revoked else "&revoke_failed=1"), status_code=303)
    clear_session_cookie(response)
    return response
