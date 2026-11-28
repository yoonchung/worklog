import logging
import os
import secrets
from datetime import UTC, datetime, timedelta

import httpx
from cryptography.fernet import Fernet
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User

load_dotenv()

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth")

# Client ID / secret of the WorkLog *GitHub App* (not an OAuth App). The App
# only asks for read-only "Pull requests" and "Metadata" permissions, and only
# sees the repositories each user chooses when installing it.
GITHUB_CLIENT_ID = os.environ.get("GITHUB_APP_CLIENT_ID", "")
GITHUB_CLIENT_SECRET = os.environ.get("GITHUB_APP_CLIENT_SECRET", "")
GITHUB_REDIRECT_URI = os.environ.get(
    "GITHUB_REDIRECT_URI", "http://localhost:8000/auth/callback"
)
# The App's URL name, as in https://github.com/apps/<slug>
GITHUB_APP_SLUG = os.environ.get("GITHUB_APP_SLUG", "")
FERNET_KEY = os.environ.get("FERNET_KEY", "")
SESSION_SECRET_KEY = os.environ.get("SESSION_SECRET_KEY", "")

GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
SESSION_COOKIE = "session"
SESSION_MAX_AGE = 60 * 60 * 24 * 7  # 7 days
# Refresh a little before expiry so a token can't expire mid-sync.
TOKEN_REFRESH_MARGIN = timedelta(minutes=5)


class GitHubAuthExpired(Exception):
    """The user's GitHub authorization can't be renewed; they must sign in again."""


def _fernet() -> Fernet:
    if not FERNET_KEY:
        raise RuntimeError("FERNET_KEY not set in environment")
    return Fernet(FERNET_KEY.encode())


def _signer() -> URLSafeTimedSerializer:
    if not SESSION_SECRET_KEY:
        raise RuntimeError("SESSION_SECRET_KEY not set in environment")
    return URLSafeTimedSerializer(SESSION_SECRET_KEY)


def encrypt_token(token: str) -> str:
    return _fernet().encrypt(token.encode()).decode()


def decrypt_token(encrypted: str) -> str:
    return _fernet().decrypt(encrypted.encode()).decode()


def create_session_cookie(user_id: int) -> str:
    return _signer().dumps({"user_id": user_id})


def decode_session_cookie(value: str) -> dict:
    return _signer().loads(value, max_age=SESSION_MAX_AGE)


def install_url() -> str | None:
    """Where a user picks which repositories WorkLog may read."""
    if not GITHUB_APP_SLUG:
        return None
    return f"https://github.com/apps/{GITHUB_APP_SLUG}/installations/new"


def apply_token_response(user: User, data: dict, now: datetime | None = None) -> None:
    """Store the tokens from a GitHub token response on the user (encrypted).

    With token expiration enabled on the App, the response includes
    expires_in / refresh_token / refresh_token_expires_in. Without it, only
    access_token is returned and the token never expires.
    """
    now = now or datetime.now(UTC)
    user.access_token = encrypt_token(data["access_token"])
    refresh = data.get("refresh_token")
    user.refresh_token = encrypt_token(refresh) if refresh else None
    expires_in = data.get("expires_in")
    user.token_expires_at = now + timedelta(seconds=int(expires_in)) if expires_in else None
    refresh_expires_in = data.get("refresh_token_expires_in")
    user.refresh_token_expires_at = (
        now + timedelta(seconds=int(refresh_expires_in)) if refresh_expires_in else None
    )


def _aware(dt: datetime | None) -> datetime | None:
    # SQLite (tests) returns naive datetimes; Postgres returns aware ones.
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _token_is_fresh(user: User, now: datetime) -> bool:
    expires_at = _aware(user.token_expires_at)
    return expires_at is None or now < expires_at - TOKEN_REFRESH_MARGIN


def _post_refresh(refresh_token: str) -> dict:
    resp = httpx.post(
        GITHUB_TOKEN_URL,
        json={
            "client_id": GITHUB_CLIENT_ID,
            "client_secret": GITHUB_CLIENT_SECRET,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
        headers={"Accept": "application/json"},
        timeout=10.0,
    )
    return resp.json()


def get_access_token(user: User, db: Session) -> str:
    """Return a usable GitHub access token for the user, refreshing it if needed.

    Commits the session when it refreshes. Raises GitHubAuthExpired when the
    token can't be renewed (refresh token missing, expired, or revoked).

    GitHub refresh tokens are single-use, so the user row is locked while
    refreshing: if the nightly sync and a web request both find the token
    expired, the second one waits, sees the new token, and doesn't try to
    reuse the old refresh token (which would fail and sign the user out).
    """
    now = datetime.now(UTC)
    if _token_is_fresh(user, now):
        return decrypt_token(user.access_token)

    locked = (
        db.query(User)
        .filter_by(id=user.id)
        .with_for_update()
        .populate_existing()
        .one()
    )
    if _token_is_fresh(locked, now):
        db.commit()  # someone else refreshed while we waited; release the lock
        return decrypt_token(locked.access_token)

    refresh_expires_at = _aware(locked.refresh_token_expires_at)
    if not locked.refresh_token or (refresh_expires_at is not None and now >= refresh_expires_at):
        db.rollback()
        raise GitHubAuthExpired(f"GitHub authorization for {locked.github_username} has expired")

    try:
        data = _post_refresh(decrypt_token(locked.refresh_token))
    except Exception:
        db.rollback()
        raise
    if not data.get("access_token"):
        db.rollback()
        logger.warning(
            "GitHub token refresh failed for %s: %s",
            locked.github_username,
            data.get("error", "unknown error"),
        )
        raise GitHubAuthExpired(f"GitHub authorization for {locked.github_username} was revoked or expired")

    apply_token_response(locked, data, now)
    db.commit()
    return data["access_token"]


@router.get("/github")
async def github_login():
    """Redirect the user to GitHub to authorize the WorkLog GitHub App."""
    if not GITHUB_CLIENT_ID:
        raise HTTPException(status_code=500, detail="GITHUB_APP_CLIENT_ID not configured")

    # Sign a random nonce as the state to prevent CSRF.
    # No `scope`: a GitHub App's access comes from its permissions and from
    # the repositories the user installed it on, not from OAuth scopes.
    state = _signer().dumps(secrets.token_hex(16))
    url = (
        "https://github.com/login/oauth/authorize"
        f"?client_id={GITHUB_CLIENT_ID}"
        f"&redirect_uri={GITHUB_REDIRECT_URI}"
        f"&state={state}"
    )
    return RedirectResponse(url)


@router.get("/callback")
async def github_callback(code: str, state: str, db: Session = Depends(get_db)):
    """Exchange the GitHub callback code for an access token and create a session."""
    # Validate state to prevent CSRF
    try:
        _signer().loads(state, max_age=300)
    except BadSignature:
        raise HTTPException(status_code=400, detail="Invalid or expired state parameter")

    # Exchange code for access token
    async with httpx.AsyncClient() as client:
        token_resp = await client.post(
            GITHUB_TOKEN_URL,
            json={
                "client_id": GITHUB_CLIENT_ID,
                "client_secret": GITHUB_CLIENT_SECRET,
                "code": code,
                "redirect_uri": GITHUB_REDIRECT_URI,
            },
            headers={"Accept": "application/json"},
            timeout=10.0,
        )

    token_data = token_resp.json()
    access_token = token_data.get("access_token")
    if not access_token:
        raise HTTPException(
            status_code=400,
            detail=f"GitHub did not return an access token: {token_data.get('error_description', token_data.get('error', 'unknown error'))}",
        )

    # Fetch the authenticated GitHub user
    async with httpx.AsyncClient() as client:
        user_resp = await client.get(
            "https://api.github.com/user",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/vnd.github+json",
            },
            timeout=10.0,
        )

    if user_resp.status_code != 200:
        raise HTTPException(status_code=502, detail="Failed to fetch GitHub user info")

    github_user = user_resp.json()
    github_id = github_user["id"]
    github_username = github_user["login"]

    # Upsert user record; tokens are encrypted before storing
    user = db.query(User).filter_by(github_id=github_id).first()
    if user:
        user.github_username = github_username
    else:
        user = User(github_id=github_id, github_username=github_username)
        db.add(user)
    apply_token_response(user, token_data)
    db.commit()
    db.refresh(user)

    # Issue a signed session cookie and redirect to home
    response = RedirectResponse(url="/")
    response.set_cookie(
        key=SESSION_COOKIE,
        value=create_session_cookie(user.id),
        httponly=True,
        samesite="lax",
        max_age=SESSION_MAX_AGE,
    )
    return response
