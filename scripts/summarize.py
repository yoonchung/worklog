import argparse
import json
import logging
import os
import sys
import re
import httpx
from pathlib import Path
from dotenv import load_dotenv

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

# Try to import Anthropic client in a couple of common ways
try:
    import anthropic
except Exception:
    anthropic = None


class LLMUnavailable(RuntimeError):
    """The configured LLM provider can't be used (misconfigured or unreachable)."""


PROVIDERS = ("anthropic", "local")


def load_anthropic_client():
    """Return a client for the provider named by LLM_PROVIDER.

    LLM_PROVIDER=anthropic (the default): the Claude API; needs ANTHROPIC_API_KEY.
    LLM_PROVIDER=local: an Anthropic-compatible local server such as LM
    Studio at LOCAL_BASE_URL. If it isn't reachable this raises instead of
    falling back to the paid API, so local testing never spends credits.

    Raises LLMUnavailable with a message fit to show the user.
    """
    load_dotenv()
    if anthropic is None:
        raise LLMUnavailable("The 'anthropic' package is not installed.")

    provider = (os.environ.get("LLM_PROVIDER") or "anthropic").strip().lower()
    if provider not in PROVIDERS:
        raise LLMUnavailable(f"LLM_PROVIDER must be one of: {', '.join(PROVIDERS)} (got '{provider}').")

    if provider == "local":
        base_url = os.environ.get("LOCAL_BASE_URL")
        if not base_url:
            raise LLMUnavailable("LLM_PROVIDER=local but LOCAL_BASE_URL is not set.")
        try:
            httpx.get(base_url, timeout=3.0)
        except httpx.HTTPError:
            raise LLMUnavailable(
                f"Local LLM server at {base_url} is not reachable. Start it (e.g. LM Studio's server) and try again."
            ) from None
        # Local servers usually ignore the key, but the SDK requires one.
        local_client = anthropic.Anthropic(base_url=base_url, api_key=os.environ.get("LOCAL_API_KEY") or "local")
        # Claude model names mean nothing to a local server, so
        # call_anthropic() sends LOCAL_MODEL instead when it's set.
        local_client.worklog_local_model = os.environ.get("LOCAL_MODEL") or None
        logger.info(
            "Using local LLM: %s (model: %s)",
            base_url,
            local_client.worklog_local_model or "server default",
        )
        return local_client

    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise LLMUnavailable("ANTHROPIC_API_KEY is not set (LLM_PROVIDER=anthropic).")
    logger.info("Using Anthropic API")
    return anthropic.Anthropic(api_key=key)


def _get_field(item_obj, field, default=None):
    if isinstance(item_obj, dict):
        return item_obj.get(field, default)
    return getattr(item_obj, field, default)


def _build_data_section(item_obj, item_type="pr") -> dict:
    if item_type == "commit":
        sha = _get_field(item_obj, "sha", "")
        message = ""
        author_name = ""
        commit_data = _get_field(item_obj, "commit", {})
        if isinstance(commit_data, dict):
            message = commit_data.get("message", "")
            author = commit_data.get("author", {})
            if isinstance(author, dict):
                author_name = author.get("name", "")
        if not message:
            message = _get_field(item_obj, "message", "")
        return {
            "sha": sha,
            "message": message,
            "author": author_name,
        }
    else:
        commit_messages = _get_field(item_obj, "commit_messages") or _get_field(item_obj, "commits") or []
        if isinstance(commit_messages, list):
            commit_messages = "\n".join(str(m) for m in commit_messages)
        return {
            "pr_number": _get_field(item_obj, "pr_number"),
            "title": _get_field(item_obj, "title", ""),
            "description": _get_field(item_obj, "body", _get_field(item_obj, "description", "")),
            "commit_messages": commit_messages,
            "repo_description": _get_field(item_obj, "repo_description"),
            "repo_language": _get_field(item_obj, "repo_language"),
            "additions": _get_field(item_obj, "additions"),
            "changed_files": _get_field(item_obj, "changed_files"),
            "labels": _get_field(item_obj, "labels", []),
            "merged_at": _get_field(item_obj, "merged_at"),
            "comments": _get_field(item_obj, "comments", []),
            "review_comments": _get_field(item_obj, "review_comments", []),
            "files": _get_field(item_obj, "files", []),
        }


def build_prompt(item_obj, item_type="pr"):
    if item_type == "commit":
        instruction = (
            "You are helping a software engineer document their work for future resume use.\n"
            "Given the following GitHub commit data, write a concise, resume-ready summary. Focus on:\n"
            "- What the commit changed or fixed\n"
            "- The technical approach or libraries involved\n"
            "- Any impact or reason behind the change\n"
            "Return a single JSON object with these fields:\n"
            "- commit_sha: string\n"
            "- summary: 1-2 sentence plain-language summary of the work\n"
            "- resume_bullet: a one-line bullet describing the result\n"
            "- is_resume_worthy: true or false\n"
            "- technical_points: array of short technical bullet points\n"
            "- tip: one short question asking for the single most useful fact missing from the data "
            "(e.g. impact, scale, or numbers) that would make the bullet stronger; empty string if nothing important is missing\n"
            "- confidence_score: float 0.0-1.0"
        )
    else:
        instruction = (
            "You are helping a software engineer document their work for future resume use.\n"
            "Given the following pull request data, write a concise, resume-ready summary. Focus on:\n"
            "- The technical problem solved or feature built\n"
            "- Business impact if apparent\n"
            "- Scale or complexity if mentioned\n"
            "Return a single JSON object with these fields:\n"
            "- pr_number: integer\n"
            "- summary: 1-2 sentence plain-language summary of the work\n"
            "- resume_bullet: a one-line bullet describing the result\n"
            "- is_resume_worthy: true or false\n"
            "- technical_points: array of short technical bullet points\n"
            "- tip: one short question asking for the single most useful fact missing from the data "
            "(e.g. impact, scale, or numbers) that would make the bullet stronger; empty string if nothing important is missing\n"
            "- confidence_score: float 0.0-1.0"
        )

    data_section = _build_data_section(item_obj, item_type)
    prompt = (
        f"{instruction}\nDATA:\n{json.dumps(data_section, indent=2, default=str)}\n"
        f"Please respond with a single JSON object only."
    )
    return prompt


def is_local_client(client) -> bool:
    return hasattr(client, "worklog_local_model")


def call_anthropic(client, prompt, model="claude-haiku-5-5", max_tokens=512, json_schema=None, effort=None):
    """Send one user prompt and return the response.

    json_schema / effort go in output_config for the Claude API: the schema
    guarantees the reply is valid JSON matching it, and effort controls how
    much the model thinks (thinking is billed as output). Local servers such
    as LM Studio may not support output_config, so for them both are left
    out and the prompt alone asks for JSON (parse_llm_response copes).
    """
    local = is_local_client(client)
    # A local client (see load_anthropic_client) carries its own model name.
    model = getattr(client, "worklog_local_model", None) or model
    kwargs = {}
    if not local:
        output_config = {}
        if effort:
            output_config["effort"] = effort
        if json_schema:
            output_config["format"] = {"type": "json_schema", "schema": json_schema}
        if output_config:
            kwargs["output_config"] = output_config
    try:
        return client.messages.create(
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
            model=model,
            **kwargs,
        )
    except Exception as e:
        raise RuntimeError(f"Anthropic API call failed: {e}") from e


# --- PR facts ---------------------------------------------------------------
# Each merged PR is turned into structured facts once. They're the raw
# material for tailored resume bullets (which pick and combine PRs for a
# role), so the extraction states only what the PR data supports.
# Bump FACTS_VERSION when the prompt or schema changes in a way that should
# re-extract existing PRs; sync re-processes rows with an older version.
FACTS_VERSION = 1

WORK_TYPES = ["feature", "bugfix", "performance", "refactor", "infrastructure", "integration",
              "security", "testing", "docs", "other"]
AREAS = ["backend", "frontend", "infrastructure", "data", "mobile", "security", "testing", "docs", "tooling"]

FACTS_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "what": {"type": "string"},
        "work_type": {"type": "string", "enum": WORK_TYPES},
        "areas": {"type": "array", "items": {"type": "string", "enum": AREAS}},
        "technologies": {"type": "array", "items": {"type": "string"}},
        "scale": {"type": "string"},
        "impact": {"type": "string"},
        "one_liner": {"type": "string"},
        "is_resume_worthy": {"type": "boolean"},
        "tip": {"type": "string"},
    },
    "required": ["summary", "what", "work_type", "areas", "technologies", "scale", "impact",
                 "one_liner", "is_resume_worthy", "tip"],
    "additionalProperties": False,
}

FACTS_INSTRUCTIONS = """You are extracting facts about one merged pull request so they can later be turned into resume bullets for a software engineer. Be accurate rather than impressive.

Rules:
- Use only what the PR data supports. Never invent numbers, metrics, users, or outcomes.
- "scale" and "impact" must be empty strings unless the data states them (e.g. "110,000 leads", "load time from 10 min to 20 s").
- Write in plain past tense without "I" (e.g. "Added ...", "Fixed ...").

Return a JSON object with:
- summary: one sentence (max ~30 words) describing the work, suitable to show the engineer.
- what: 1-2 sentences on what was built or changed and why, including notable technical approach.
- work_type: the single best category: """ + ", ".join(WORK_TYPES) + """.
- areas: the parts of the stack involved, from: """ + ", ".join(AREAS) + """.
- technologies: languages, frameworks, services, and tools clearly involved (e.g. "FastAPI", "PostgreSQL", "GitHub Actions"); no generic words like "code".
- scale: size stated in the data (data volume, users, requests, files), or "".
- impact: outcome stated in the data (performance, reliability, cost, user-facing effect), or "".
- one_liner: under 20 words, dense with keywords, for quickly matching this PR to a job description.
- is_resume_worthy: true if a hiring manager would care (real feature, fix, or improvement); false for trivial changes such as typos, version bumps, or formatting.
- tip: one short question asking the engineer for the single most useful missing fact (impact, scale, numbers, who it helped) that would make this work stand out; "" if nothing important is missing."""


def build_facts_prompt(pr_info) -> str:
    data_section = _build_data_section(pr_info, "pr")
    return (
        f"{FACTS_INSTRUCTIONS}\n\nPR DATA:\n{json.dumps(data_section, indent=2, default=str)}\n\n"
        "Respond with the JSON object only."
    )


def _clean_str(value, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _clean_list(value, limit: int, allowed=None) -> list[str]:
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            continue
        item = item.strip()[:60]
        if allowed is not None:
            item = item.lower()
            if item not in allowed:
                continue
        if item not in out:
            out.append(item)
    return out[:limit]


def normalize_facts(raw: dict) -> dict:
    """Coerce a model reply into the facts shape.

    The Claude API's structured output already guarantees the schema, but
    local models only follow the prompt, so every field is checked, bounded,
    and defaulted here. Older replies with "notes" instead of "tip" work too.
    """
    raw = raw if isinstance(raw, dict) else {}
    work_type = _clean_str(raw.get("work_type"), 40).lower()
    tip = raw.get("tip") if isinstance(raw.get("tip"), str) and raw.get("tip").strip() else raw.get("notes")
    summary = _clean_str(raw.get("summary"), 400)
    return {
        "summary": summary,
        "what": _clean_str(raw.get("what"), 600) or summary,
        "work_type": work_type if work_type in WORK_TYPES else "other",
        "areas": _clean_list(raw.get("areas"), 5, allowed=AREAS),
        "technologies": _clean_list(raw.get("technologies"), 12),
        "scale": _clean_str(raw.get("scale"), 200),
        "impact": _clean_str(raw.get("impact"), 300),
        "one_liner": _clean_str(raw.get("one_liner"), 200) or summary[:200],
        "is_resume_worthy": raw.get("is_resume_worthy") is True,
        "tip": _clean_str(tip, 300),
    }


def determine_item_type(item_obj):
    """Determine whether item_obj is a PR or commit based on its attributes."""
    if isinstance(item_obj, dict):
        # Check for commit-specific fields first
        if "sha" in item_obj or "commit" in item_obj:
            return "commit"
        # Check for PR-specific fields
        if "number" in item_obj and "title" in item_obj:
            return "pr"
        # Default to PR if we can't determine
        return "pr"
    # For non-dict objects, check for attributes
    if hasattr(item_obj, "sha") or hasattr(item_obj, "commit"):
        return "commit"
    if hasattr(item_obj, "number") and hasattr(item_obj, "title"):
        return "pr"
    return "pr"


def parse_llm_response(resp) -> dict:
    """Parse LLM response into a summary dict, handling various response formats."""
    if hasattr(resp, "content") and isinstance(resp.content, list) and len(resp.content) > 0:
        # With thinking on (the default on current models), thinking blocks
        # come before the answer, so take the first text block.
        text = next((b.text for b in resp.content if getattr(b, "type", "text") == "text"), "")
    elif isinstance(resp, str):
        text = resp
    else:
        logger.warning("Could not parse LLM response as JSON, using raw text as summary")
        return {"summary": str(resp)}

    if text:
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
        m = re.search(r"\{[\s\S]*\}", text)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass

    logger.warning("Could not parse LLM response as JSON, using raw text as summary")
    return {"summary": text or ""}

def summarize_items(item_list, client, item_type="pr", model="claude-haiku-4-5", max_tokens=512):
    results = []
    total = len(item_list)
    for i, item in enumerate(item_list, 1):
        logger.info("[%d/%d] Summarizing %s...", i, total, item_type)
        prompt = build_prompt(item, item_type=item_type)
        try:
            resp = call_anthropic(client, prompt, model=model, max_tokens=max_tokens)
        except Exception as e:
            logger.error("[%d/%d] Failed to summarize item: %s", i, total, e)
            continue

        parsed = parse_llm_response(resp)

        if item_type == "pr":
            parsed["pr_number"] = _get_field(item, "pr_number") or _get_field(item, "number")
        else:
            parsed["commit_sha"] = _get_field(item, "sha")
        parsed["_model_used"] = getattr(resp, "model", None) or model
        results.append(parsed)
        logger.info("[%d/%d] Done", i, total)
    return results


def resolve_input_path(user_input=None):
    """Resolve input file path with priority: CLI arg > pull_requests.json > stdin"""
    if user_input and user_input != "-":
        return user_input
    worklog_dir = Path(__file__).resolve().parent.parent
    default_json = worklog_dir / "pull_requests.json"
    if default_json.exists():
        return str(default_json)
    return None


def load_input(path_or_dash):
    if not path_or_dash or path_or_dash == "-":
        data = sys.stdin.read()
        if not data.strip():
            raise RuntimeError("No input on stdin")
        obj = json.loads(data)
        return obj
    else:
        with open(path_or_dash, "r", encoding="utf-8") as f:
            return json.load(f)


def main():
    parser = argparse.ArgumentParser(description="Summarize PR or commit JSON using Anthropic")
    parser.add_argument("input", nargs="?", default=None, help="Path to JSON file. Defaults to pull_requests.json in worklog, or stdin if not found.")
    parser.add_argument("output", nargs="?", default=None, help="Output JSON filename. Defaults to summaries.json in worklog root.")
    parser.add_argument("--model", default="claude-haiku-4-5", help="Anthropic model to use")
    parser.add_argument("--max-tokens", type=int, default=512, help="Max tokens to request from the model")
    args = parser.parse_args()

    input_path = resolve_input_path(args.input)
    client = load_anthropic_client()

    raw = load_input(input_path)
    if isinstance(raw, dict):
        item_list = [raw]
    elif isinstance(raw, list):
        item_list = raw
    else:
        raise RuntimeError("Input JSON must be an object or array of objects representing PRs or commits")

    item_type = determine_item_type(item_list[0])
    output_filename = args.output if args.output else "summaries.json"
    output_path = Path(__file__).resolve().parent.parent / output_filename
    summaries = []  # Initialize to avoid unbound error in except block

    try:
        summaries = summarize_items(item_list, client, item_type=item_type, model=args.model, max_tokens=args.max_tokens)
    except Exception as e:
        logger.error("Error during summarization: %s", e)
        if summaries:
            logger.warning("Saving %d partial results to %s", len(summaries), output_path)
            with output_path.open("w", encoding="utf-8") as f:
                json.dump(summaries, f, indent=2, ensure_ascii=False)
        raise

    with output_path.open("w", encoding="utf-8") as f:
        json.dump(summaries, f, indent=2, ensure_ascii=False)
    logger.info("Summaries saved to %s", output_path)


if __name__ == "__main__":
    main()
