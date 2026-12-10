import hmac
import logging
import os
import secrets
from datetime import UTC, datetime, timedelta

import httpx
from cryptography.fernet import Fernet
from dotenv import load_dotenv
from fastapi import APIRouter, Cookie, Depends, HTTPException, Response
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
# Ties a sign-in attempt to the browser that started it (see github_login).
OAUTH_STATE_COOKIE = "oauth_state"
OAUTH_STATE_MAX_AGE = 300  # 5 minutes to finish signing in on GitHub


def _cookie_secure() -> bool:
    """Whether cookies get the Secure flag (sent over HTTPS only).

    SESSION_COOKIE_SECURE=true/false overrides; otherwise it follows the
    callback URL, so an https deploy gets Secure cookies and
    http://localhost keeps working without extra settings.
    """
    override = os.environ.get("SESSION_COOKIE_SECURE", "").strip().lower()
    if override in ("true", "1", "yes"):
        return True
    if override in ("false", "0", "no"):
        return False
    return GITHUB_REDIRECT_URI.lower().startswith("https://")


COOKIE_SECURE = _cookie_secure()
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


def set_session_cookie(response: Response, user_id: int) -> None:
    response.set_cookie(
        key=SESSION_COOKIE,
        value=create_session_cookie(user_id),
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
        max_age=SESSION_MAX_AGE,
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, httponly=True, secure=COOKIE_SECURE, samesite="lax")


def revoke_github_authorization(access_token: str) -> bool:
    """Revoke WorkLog's authorization for this GitHub user.

    DELETE /applications/{client_id}/grant invalidates every token GitHub
    issued to WorkLog for the user and removes the authorization, so the user
    would have to approve WorkLog again to use it. It does not uninstall the
    GitHub App from their repositories; that needs the App's private key,
    which WorkLog doesn't use, so users are pointed to GitHub's settings.

    Returns True if GitHub confirmed (204) or the grant was already gone (404).
    """
    try:
        resp = httpx.request(
            "DELETE",
            f"https://api.github.com/applications/{GITHUB_CLIENT_ID}/grant",
            auth=(GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET),
            json={"access_token": access_token},
            headers={"Accept": "application/vnd.github+json"},
            timeout=10.0,
        )
    except httpx.HTTPError as e:
        logger.warning("Revoking GitHub authorization failed: %s", e)
        return False
    if resp.status_code in (204, 404):
        return True
    logger.warning("Revoking GitHub authorization failed: HTTP %d", resp.status_code)
    return False


@router.get("/github")
async def github_login():
    """Redirect the user to GitHub to authorize the WorkLog GitHub App."""
    if not GITHUB_CLIENT_ID:
        raise HTTPException(status_code=500, detail="GITHUB_APP_CLIENT_ID not configured")

    # CSRF protection for the sign-in flow: the random nonce goes both into
    # the signed `state` sent to GitHub and into a short-lived cookie in this
    # browser. The callback requires both to match, so a callback URL started
    # in someone else's browser (e.g. to sign the victim into the attacker's
    # GitHub account) is rejected. A signed state alone can't tell browsers apart.
    # No `scope`: a GitHub App's access comes from its permissions and from
    # the repositories the user installed it on, not from OAuth scopes.
    nonce = secrets.token_urlsafe(16)
    state = _signer().dumps(nonce)
    url = (
        "https://github.com/login/oauth/authorize"
        f"?client_id={GITHUB_CLIENT_ID}"
        f"&redirect_uri={GITHUB_REDIRECT_URI}"
        f"&state={state}"
    )
    response = RedirectResponse(url)
    response.set_cookie(
        key=OAUTH_STATE_COOKIE,
        value=nonce,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",  # sent on GitHub's top-level redirect back to us
        max_age=OAUTH_STATE_MAX_AGE,
        path="/auth",
    )
    return response


def _state_matches(state: str, cookie_nonce: str | None) -> bool:
    if not cookie_nonce:
        return False
    try:
        nonce = _signer().loads(state, max_age=OAUTH_STATE_MAX_AGE)
    except BadSignature:
        return False
    return isinstance(nonce, str) and hmac.compare_digest(nonce, cookie_nonce)


@router.get("/callback")
async def github_callback(
    state: str,
    code: str | None = None,
    error: str | None = None,
    oauth_state: str | None = Cookie(default=None),
    db: Session = Depends(get_db),
):
    """Exchange the GitHub callback code for an access token and create a session."""
    if not _state_matches(state, oauth_state):
        raise HTTPException(
            status_code=400,
            detail="Sign-in link is invalid or expired. Start again from the WorkLog home page.",
        )
    if error or not code:
        # e.g. the user clicked Cancel on GitHub (error=access_denied)
        response = RedirectResponse(url="/")
        response.delete_cookie(OAUTH_STATE_COOKIE, path="/auth")
        return response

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
    set_session_cookie(response, user.id)
    response.delete_cookie(OAUTH_STATE_COOKIE, path="/auth")
    return response


@router.post("/logout")
async def logout():
    """End this browser's session.

    GitHub tokens are kept, so the nightly sync keeps running. (POST so a
    link on another site can't sign people out; SameSite=Lax cookies aren't
    sent on cross-site POSTs.)
    """
    response = RedirectResponse(url="/", status_code=303)
    clear_session_cookie(response)
    return response
