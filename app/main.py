import logging
import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from app.templating import STATIC_DIR, templates
from itsdangerous import BadSignature

load_dotenv()

from app.account import router as account_router
from app.auth import GitHubAuthExpired, decode_session_cookie, router as auth_router
from app.repos import router as repos_router
from app import sync_jobs, tailor
from app.scheduler import start_scheduler, stop_scheduler
from app.summaries import history_router, router as summaries_router
from app.tailor_routes import router as tailor_router

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Sync jobs run in this process; any left "running" died with the last one.
    sync_jobs.mark_interrupted_runs()
    tailor.mark_interrupted()
    start_scheduler()
    yield
    stop_scheduler()
    sync_jobs.shutdown()
    tailor.shutdown()


app = FastAPI(title="WorkLog", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

app.include_router(auth_router)
app.include_router(repos_router)
app.include_router(summaries_router)
app.include_router(history_router)
app.include_router(tailor_router)
app.include_router(account_router)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.error("Unhandled error on %s: %s", request.url.path, exc, exc_info=True)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


@app.exception_handler(GitHubAuthExpired)
async def github_auth_expired_handler(request: Request, exc: GitHubAuthExpired):
    # Page loads go straight back through GitHub sign-in; fetch() calls
    # (e.g. the Sync button) get a message they can show.
    if request.method == "GET":
        return RedirectResponse(url="/auth/github")
    return JSONResponse(
        status_code=401,
        content={"detail": "Your GitHub sign-in expired. Reload the page to sign in again."},
    )


@app.exception_handler(401)
async def unauthorized_handler(request: Request, exc):
    return RedirectResponse(url="/auth/github")


# Shown as "Last updated" on the privacy policy and terms; change it whenever
# either document changes.
LEGAL_UPDATED = "November 27, 2026"
CONTACT_EMAIL = os.environ.get("CONTACT_EMAIL", "").strip()
# Without CONTACT_EMAIL, "Contact" links point at the project's issue tracker.
CONTACT_FALLBACK_URL = "https://github.com/yoonchung/worklog/issues"


def _public_context() -> dict:
    """Template values shared by the public pages (landing, privacy, terms)."""
    if CONTACT_EMAIL:
        href, label = f"mailto:{CONTACT_EMAIL}", CONTACT_EMAIL
    else:
        href, label = CONTACT_FALLBACK_URL, "GitHub issues"
    return {"contact_href": href, "contact_label": label, "legal_updated": LEGAL_UPDATED}


@app.get("/", response_class=HTMLResponse)
async def root(request: Request):
    session = request.cookies.get("session")
    if session:
        try:
            decode_session_cookie(session)
            return RedirectResponse(url="/repos")
        except BadSignature:
            pass
    context = _public_context()
    # Set by /account/delete's redirect; only changes the notice shown.
    context["account_deleted"] = request.query_params.get("account_deleted") == "1"
    context["revoke_failed"] = request.query_params.get("revoke_failed") == "1"
    return templates.TemplateResponse(request, "index.html", context)


@app.get("/privacy", response_class=HTMLResponse)
async def privacy(request: Request):
    return templates.TemplateResponse(request, "privacy.html", _public_context())


@app.get("/terms", response_class=HTMLResponse)
async def terms(request: Request):
    return templates.TemplateResponse(request, "terms.html", _public_context())


@app.get("/health")
async def health():
    return {"status": "ok"}
