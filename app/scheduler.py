import logging

from apscheduler.schedulers.background import BackgroundScheduler

logger = logging.getLogger(__name__)

_scheduler = BackgroundScheduler()


def _run_all_syncs():
    """Nightly: sync every connected repo, one at a time.

    Uses the same job as the Sync button (app/sync_jobs.py), so each run is
    recorded in sync_logs the same way, and a repo that is already syncing
    (e.g. someone just clicked Sync) is skipped instead of run twice.
    """
    from app import database, sync_jobs
    from app.models import Repository

    db = database.SessionLocal()
    try:
        repo_ids = [rid for (rid,) in db.query(Repository.id).order_by(Repository.id).all()]
        logger.info("Auto-sync starting for %d repo(s)", len(repo_ids))
        for repo_id in repo_ids:
            try:
                log = sync_jobs.start_sync(db, repo_id)
            except sync_jobs.SyncAlreadyRunning:
                logger.info("Auto-sync: repo %d is already syncing, skipping", repo_id)
                continue
            except Exception as exc:  # e.g. repo deleted meanwhile
                db.rollback()
                logger.error("Auto-sync: could not start repo %d: %s", repo_id, exc)
                continue
            # Already on the scheduler's background thread, so run inline:
            # one repo at a time keeps API and LLM usage steady overnight.
            sync_jobs.run_sync_job(log.id)
    finally:
        db.close()


def start_scheduler():
    _scheduler.add_job(
        _run_all_syncs,
        "interval",
        hours=24,
        id="auto_sync",
        replace_existing=True,
    )
    _scheduler.start()
    logger.info("Scheduler started — auto-sync every 24 hours")


def stop_scheduler():
    if _scheduler.running:
        _scheduler.shutdown()
        logger.info("Scheduler stopped")
