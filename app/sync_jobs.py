"""Run repository syncs in the background and track them in sync_logs.

A sync can take minutes (one LLM call per new PR), far longer than a web
request should wait, so the Sync button only *starts* one:

1. start_sync() records a sync_logs row with status "running". The repo row
   is locked while checking, so two clicks (or a click during the nightly
   run) can't start two syncs of the same repo.
2. submit() runs run_sync_job() on a small thread pool. The job uses its own
   DB session, reports progress into the row after each PR, and finishes it
   as "success" or "error".
3. The page polls the latest row for progress (see app/repos.py).

Jobs live in this process, so a restart kills them; mark_interrupted_runs()
closes out their rows on startup. That assumes one app process, which the
in-process nightly scheduler already requires.
"""
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from app import database
from app.auth import get_access_token
from app.models import Repository
from app.models.sync_log import SyncLog
from app.sync import run_sync

logger = logging.getLogger(__name__)

MAX_CONCURRENT_SYNCS = 2
# A "running" row older than this is treated as dead (e.g. the thread was
# killed without a restart), so it doesn't block new syncs forever.
STALE_AFTER = timedelta(hours=2)

_executor = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_SYNCS, thread_name_prefix="sync")


class SyncAlreadyRunning(Exception):
    def __init__(self, log: SyncLog):
        super().__init__(f"A sync of this repository is already running (started {log.synced_at})")
        self.log = log


def _aware(dt: datetime | None) -> datetime | None:
    # SQLite (tests) returns naive datetimes; Postgres returns aware ones.
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def latest_log(db: Session, repo_id: int) -> SyncLog | None:
    return (
        db.query(SyncLog)
        .filter_by(repo_id=repo_id)
        .order_by(SyncLog.synced_at.desc(), SyncLog.id.desc())
        .first()
    )


def is_active(log: SyncLog | None, now: datetime | None = None) -> bool:
    """True if this log row is a sync that is still running."""
    if log is None or log.status != "running":
        return False
    now = now or datetime.now(UTC)
    return now - _aware(log.synced_at) < STALE_AFTER


def start_sync(db: Session, repo_id: int) -> SyncLog:
    """Record a new running sync for the repo and return its log row.

    Raises SyncAlreadyRunning if one is already running. Commits.
    """
    db.query(Repository).filter_by(id=repo_id).with_for_update().one()
    current = latest_log(db, repo_id)
    if is_active(current):
        db.rollback()
        raise SyncAlreadyRunning(current)
    log = SyncLog(
        repo_id=repo_id,
        synced_at=datetime.now(UTC),
        status="running",
        prs_synced=0,
        prs_skipped=0,
    )
    db.add(log)
    db.commit()
    return log


def run_sync_job(log_id: int) -> None:
    """Run the sync recorded by log_id to completion, updating its row."""
    db = database.SessionLocal()
    try:
        log = db.get(SyncLog, log_id)
        if log is None:
            logger.error("Sync job %s: log row not found", log_id)
            return
        repo = db.get(Repository, log.repo_id)

        def on_progress(saved: int, skipped: int, total: int) -> None:
            log.prs_synced, log.prs_skipped, log.prs_total = saved, skipped, total
            db.commit()

        try:
            access_token = get_access_token(repo.user, db)
            result = run_sync(repo, access_token, db, on_progress=on_progress)
        except Exception as exc:
            db.rollback()
            logger.error("Sync of %s failed: %s", repo.full_name, exc)
            log.status = "error"
            log.error_message = str(exc)[:500]
        else:
            log.prs_synced = result["synced"]
            log.prs_skipped = result["skipped"]
            log.status = "success"
            logger.info(
                "Sync of %s finished: %d new, %d failed", repo.full_name, result["synced"], result["skipped"]
            )
        log.finished_at = datetime.now(UTC)
        db.commit()
    except Exception:
        # Last resort, e.g. the DB went away: don't leave the row "running".
        logger.exception("Sync job %s crashed", log_id)
        db.rollback()
        try:
            log = db.get(SyncLog, log_id)
            if log is not None and log.status == "running":
                log.status = "error"
                log.error_message = "Sync stopped unexpectedly"
                log.finished_at = datetime.now(UTC)
                db.commit()
        except Exception:
            logger.exception("Could not mark sync job %s as failed", log_id)
    finally:
        db.close()


def submit(log_id: int) -> None:
    _executor.submit(run_sync_job, log_id)


def mark_interrupted_runs() -> int:
    """On startup: close out rows left "running" by a previous process."""
    db = database.SessionLocal()
    try:
        rows = db.query(SyncLog).filter_by(status="running").all()
        now = datetime.now(UTC)
        for log in rows:
            log.status = "error"
            log.error_message = "Interrupted because the server restarted. Sync again to continue."
            log.finished_at = now
        db.commit()
        if rows:
            logger.warning("Marked %d interrupted sync(s) as failed", len(rows))
        return len(rows)
    finally:
        db.close()


def shutdown() -> None:
    _executor.shutdown(wait=False, cancel_futures=True)
