import logging
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.orm import Session

_SCRIPTS_DIR = str(Path(__file__).resolve().parent.parent / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from fetch import extract_pr_evaluation_data, fetch_merged_pull_requests, raw_pr_data
from summarize import (
    FACTS_SCHEMA,
    FACTS_VERSION,
    build_facts_prompt,
    call_anthropic,
    load_anthropic_client,
    normalize_facts,
    parse_llm_response,
)

from app.models import PullRequest, Summary
from app.models.repository import Repository

logger = logging.getLogger(__name__)

# Fact extraction is high-volume and simple: the cheapest current model at
# low effort. max_tokens leaves room for (low-effort) thinking plus the JSON.
DEFAULT_MODEL = "claude-haiku-5-5"
DEFAULT_MAX_TOKENS = 2048
EXTRACTION_EFFORT = "low"
SYNC_COOLDOWN_SECONDS = 3600  # 1 hour


def seconds_until_sync_allowed(repo: Repository) -> int | None:
    """Returns seconds remaining in cooldown, or None if a sync is allowed now."""
    if repo.last_synced_at is None:
        return None
    last = repo.last_synced_at
    if last.tzinfo is None:  # SQLite drops the timezone; values are stored as UTC
        last = last.replace(tzinfo=UTC)
    elapsed = (datetime.now(UTC) - last).total_seconds()
    remaining = SYNC_COOLDOWN_SECONDS - elapsed
    return int(remaining) if remaining > 0 else None


def _tip(summary_dict: dict) -> str | None:
    """The model's tip: "tip" in the current prompt, "notes" in the old one."""
    tip = summary_dict.get("tip") or summary_dict.get("notes")
    return tip.strip() or None if isinstance(tip, str) else None


def save_pr_and_summary(session: Session, repo_id: int, pr_obj, pr_info: dict, summary_dict: dict):
    raw = raw_pr_data(pr_obj)
    if raw is None:
        raw = {
            "number": pr_obj.number,
            "title": pr_obj.title,
            "body": pr_obj.body,
            "merged_at": str(pr_obj.merged_at),
        }

    pr = session.query(PullRequest).filter_by(repo_id=repo_id, github_pr_number=pr_obj.number).first()
    if not pr:
        pr = PullRequest(
            repo_id=repo_id,
            github_pr_number=pr_obj.number,
            title=pr_obj.title,
            description=pr_obj.body,
            merged_at=pr_obj.merged_at,
            commits=pr_info.get("commit_messages"),
            raw_data=raw,
            created_at=datetime.now(UTC),
        )
        session.add(pr)
        session.flush()

    summary = session.query(Summary).filter_by(pull_request_id=pr.id).first()
    if summary:
        # Refresh only what the model owns (text and tip). is_resume_worthy
        # and user_notes belong to the user once a summary exists, so a
        # re-sync must not overwrite the stars and notes they have edited.
        summary.summary_text = summary_dict.get("summary", "")
        summary.ai_tip = _tip(summary_dict)
        summary.facts = summary_dict.get("facts")
        summary.facts_version = FACTS_VERSION if summary_dict.get("facts") else None
        summary.generated_at = datetime.now(UTC)
    else:
        # On first creation the model's verdict is a starting suggestion the
        # user can change. Its tip goes to ai_tip; user_notes starts empty.
        summary = Summary(
            pull_request_id=pr.id,
            summary_text=summary_dict.get("summary", ""),
            is_resume_worthy=summary_dict.get("is_resume_worthy", False),
            ai_tip=_tip(summary_dict),
            facts=summary_dict.get("facts"),
            facts_version=FACTS_VERSION if summary_dict.get("facts") else None,
            user_notes=None,
            generated_at=datetime.now(UTC),
        )
        session.add(summary)
    session.flush()
    return pr, summary


_save_pr_and_summary = save_pr_and_summary  # older name, kept for callers/tests


def extract_facts(client, pr_info: dict, model: str = DEFAULT_MODEL) -> dict:
    """Ask the model for one PR's facts; returns the dict save_pr_and_summary takes."""
    resp = call_anthropic(
        client,
        build_facts_prompt(pr_info),
        model=model,
        max_tokens=DEFAULT_MAX_TOKENS,
        json_schema=FACTS_SCHEMA,
        effort=EXTRACTION_EFFORT,
    )
    facts = normalize_facts(parse_llm_response(resp))
    return {"summary": facts["summary"], "tip": facts["tip"], "is_resume_worthy": facts["is_resume_worthy"], "facts": facts}


def _already_summarized_pr_numbers(session: Session, repo_id: int) -> set[int]:
    """PRs whose summary has facts from the current extraction version.

    Summaries from before facts existed (or from an older FACTS_VERSION) are
    not counted, so the next sync re-extracts them; that refresh keeps the
    user's stars and notes (see _save_pr_and_summary)."""
    rows = (
        session.query(PullRequest.github_pr_number)
        .join(Summary, Summary.pull_request_id == PullRequest.id)
        .filter(PullRequest.repo_id == repo_id, Summary.facts_version == FACTS_VERSION)
        .distinct()
        .all()
    )
    return {number for (number,) in rows}


def run_sync(
    repo: Repository,
    access_token: str,
    session: Session,
    on_progress: Callable[[int, int, int], None] | None = None,
) -> dict:
    """Summarize the user's merged PRs in a repo that don't have a summary yet.

    Only PRs authored by the repo owner's GitHub login are considered, and a
    PR is sent to the LLM at most once: PRs that already have a summary are
    skipped without fetching their details. PRs whose summary failed on an
    earlier run have no summary, so they are retried automatically.

    on_progress(saved, skipped, to_summarize), if given, is called once the
    PRs to summarize are known and again after each one.
    """
    author = repo.user.github_username
    logger.info("Starting sync for %s (author: %s)", repo.full_name, author)
    merged_prs = fetch_merged_pull_requests(repo.full_name, access_token, author=author)
    done = _already_summarized_pr_numbers(session, repo.id)
    pending = [pr for pr in merged_prs if pr.number not in done]
    logger.info(
        "Found %d merged PR(s) by %s in %s; %d already summarized, %d to summarize",
        len(merged_prs),
        author,
        repo.full_name,
        len(merged_prs) - len(pending),
        len(pending),
    )

    if on_progress:
        on_progress(0, 0, len(pending))
    client = load_anthropic_client() if pending else None

    saved = 0
    skipped = 0
    for pr in pending:
        try:
            pr_info = extract_pr_evaluation_data(pr)
            summary_dict = extract_facts(client, pr_info)
        except Exception as e:
            logger.error("Failed to summarize PR #%d: %s", pr.number, e)
            skipped += 1
            if on_progress:
                on_progress(saved, skipped, len(pending))
            continue

        try:
            with session.begin_nested():
                _save_pr_and_summary(session, repo.id, pr, pr_info, summary_dict)
            saved += 1
        except Exception as e:
            logger.error("Failed to save PR #%d to DB: %s", pr.number, e)
            skipped += 1
        if on_progress:
            on_progress(saved, skipped, len(pending))

    repo.last_synced_at = datetime.now(UTC)
    session.commit()
    logger.info("Sync complete for %s: %d saved, %d skipped", repo.full_name, saved, skipped)
    return {
        "synced": saved,
        "skipped": skipped,
        "already_summarized": len(merged_prs) - len(pending),
        "total": len(merged_prs),
    }
