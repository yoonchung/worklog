# WorkLog

WorkLog turns your GitHub pull request history into resume-ready bullet points.

## The problem

After a few years of engineering work, it's hard to remember what you actually built. Your GitHub history has the raw material — merged PRs, commit messages, code diffs — but it takes real effort to translate that into something you can put on a resume. Most engineers either skip this work entirely or write vague bullets like "contributed to backend services."

WorkLog automates the translation. It reads your merged PRs, sends each one to Claude with context about the code changes and commit messages, and generates a structured summary. You flag the ones worth keeping, add notes where GitHub doesn't tell the full story, and export polished bullet points ready to paste into a resume or LinkedIn.

## What it does

1. **Connect a repository**: sign in with GitHub, choose which repos WorkLog may read (read-only), and connect them
2. **Sync**: each merged PR you opened is read once and turned into structured facts (what was built, technologies, any stated scale or impact), with Claude Haiku 5.5; new PRs are picked up nightly
3. **Work history**: check what WorkLog extracted, add notes with facts GitHub doesn't have, and exclude trivial or confidential PRs
4. **Tailor to a role**: paste a job description or pick a role; WorkLog ranks your PRs for it (Haiku 5.5) and writes 4-8 bullets (Claude Sonnet 5.5), each linked to the PRs it came from. Numbers not found in the sources are flagged, and missing ones become placeholders like `[X%]`. Versions are saved per role.

![A tailored version in WorkLog](docs/screenshot.png)

## Tech stack

- **Backend:** Python 3.11+, FastAPI, SQLAlchemy 2, PostgreSQL, Alembic migrations
- **AI:** Claude Haiku 5.5 for per-PR fact extraction and ranking; Claude Sonnet 5.5 (with server-side refusal fallback) for tailored bullets; optionally a local model through LM Studio's Anthropic-compatible API
- **Auth and security:** read-only GitHub App (expiring user tokens with refresh), signed HttpOnly/Secure session cookies, browser-bound OAuth state, Fernet-encrypted tokens at rest
- **Background work:** sync and tailoring jobs on a small thread pool with progress stored in the database; nightly sync with APScheduler
- **Frontend:** server-rendered Jinja2 templates, one shared stylesheet (light and dark), a little vanilla JavaScript
- **Tests:** pytest (in-memory SQLite, GitHub and Anthropic stubbed)

## Running locally

**Prerequisites:** Python 3.11+, PostgreSQL

**1. Clone and install**
```bash
git clone https://github.com/yoonchung/worklog
cd worklog
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

**2. Create a GitHub App**

WorkLog signs in through a GitHub App (not an OAuth App), so it only gets read-only access to pull requests, and only on the repositories each user picks.

Go to [github.com/settings/apps/new](https://github.com/settings/apps/new) and set:

| Setting | Value |
|---|---|
| GitHub App name | anything unique, e.g. `WorkLog Dev (<your-username>)` |
| Homepage URL | `http://localhost:8000` |
| Callback URL | `http://localhost:8000/auth/callback` |
| Expire user authorization tokens | ✅ checked |
| Request user authorization (OAuth) during installation | ☐ unchecked |
| Setup URL (under Post installation) | `http://localhost:8000/repos`, with **Redirect on update** ✅ |
| Webhook → Active | ☐ unchecked |
| Repository permissions | **Pull requests: Read-only** (Metadata: Read-only is added automatically). Nothing else. |
| Where can this GitHub App be installed? | Only on this account (switch to Any account for production) |

After creating it, note the **Client ID** and the app's URL name (the `<slug>` in `github.com/apps/<slug>`), then click **Generate a new client secret**. No private key or webhook secret is needed.

**3. Configure environment**

Create a `.env` file:
```
# LLM: "anthropic" (default) uses the Claude API; "local" uses an
# Anthropic-compatible local server (e.g. LM Studio) and fails instead of
# falling back to the paid API when it isn't running.
LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=...          # needed for LLM_PROVIDER=anthropic
# LOCAL_BASE_URL=http://localhost:1234
# LOCAL_MODEL=qwen/qwen4-35b-a3b   # full LM Studio model identifier; load it with a 32K context
# LOCAL_THINKING_BUDGET=1024       # only if your local engine requires thinking (LM Studio + Qwen 4 does)

GITHUB_APP_CLIENT_ID=...   # the GitHub App's Client ID
GITHUB_APP_CLIENT_SECRET=...
GITHUB_APP_SLUG=...        # from github.com/apps/<slug>
GITHUB_REDIRECT_URI=http://localhost:8000/auth/callback

SESSION_SECRET_KEY=any-long-random-string
FERNET_KEY=...  # generate with the command below
```

Generate a Fernet key:
```bash
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

**4. Set up the database**
```bash
createdb worklog_db
alembic upgrade head
```

Schema changes are managed with Alembic (`migrations/`). A database created earlier with `scripts/db_create_tables.py` matches the first migration, so mark it as such once and then upgrade:

```bash
alembic stamp 0001
alembic upgrade head
```

To change a model: edit it, then `alembic revision --autogenerate -m "describe change"`, review the generated file, and `alembic upgrade head`.

**5. Run**
```bash
uvicorn app.main:app --reload
```

Open [http://localhost:8000](http://localhost:8000).

## Architecture

```
app/
  auth.py         — GitHub App sign-in, token refresh, session cookies, token encryption
  repos.py        — Repository CRUD + sync trigger
  summaries.py    — Summary list + inline PATCH for flags and notes
  export.py       — Filtered export view + AI polish endpoint
  sync.py         — Pipeline: fetch PRs → summarize → persist to DB
scripts/
  fetch.py        — GitHub API (PyGithub): fetches merged PRs, extracts metadata
  summarize.py    — Anthropic API: builds prompts, calls Claude, parses JSON
  run_pipeline.py — CLI orchestrator (fetch + summarize + DB write)
```

**A few decisions worth noting:**

**Sync runs as a background job.** A first sync can take minutes (one LLM call per PR), so the Sync button only starts it: `app/sync_jobs.py` records a `sync_logs` row with status `running` and runs the job on a small thread pool with its own DB session. The job writes progress into that row after each PR, and the page polls `GET /repos/{id}/sync-status` to show "3 of 17 summarized". The repo row is locked while starting a job, so double clicks or a click during the nightly run can't sync the same repo twice; the nightly scheduler runs the same job, one repo at a time. Jobs are threads (PyGithub and the Anthropic SDK are blocking), which lets the web app reuse the CLI pipeline unchanged, and means a restart kills them: on startup, rows left `running` are marked as interrupted, and the summaries saved before the restart are kept. This (and the in-process scheduler) assumes **a single app process**; run one worker/replica, or move jobs to a real queue first.

**Per-PR savepoints.** The sync pipeline wraps each PR's DB write in `session.begin_nested()`, which maps to a PostgreSQL savepoint. If one PR fails (e.g., the LLM returns malformed JSON), only that PR is rolled back — the rest of the sync proceeds. Without savepoints, any single failure would abort the entire sync session.

**`timestamptz` everywhere.** All datetime columns use `DateTime(timezone=True)` (PostgreSQL `TIMESTAMP WITH TIME ZONE`). The naive alternative (`TIMESTAMP WITHOUT TIME ZONE`) caused a real bug: psycopg2 silently converts timezone-aware datetimes to local time on write, so a sync timestamp written at UTC midnight would be read back as 17:00 local time (PDT), making the 1-hour cooldown guard compare UTC against local time and fire immediately instead of blocking.

**GitHub App instead of an OAuth App.** An OAuth App can only ask for the `repo` scope to read private PRs, which grants read *and write* access to every private repo the user has. A GitHub App asks for read-only Pull requests access and only sees the repositories the user installs it on. Its user tokens expire after 8 hours, so `get_access_token()` refreshes them with the stored refresh token. GitHub refresh tokens are single-use, so the user row is locked (`SELECT ... FOR UPDATE`) during a refresh: if the nightly sync and a web request both find the token expired, the second waits and uses the new token instead of replaying the old refresh token and signing the user out.

**Fernet for token storage.** GitHub access tokens are encrypted with Fernet symmetric encryption before being stored in the database. The key lives in the environment, not the DB. This means a database leak doesn't expose live GitHub tokens.

**Session cookies, not JWTs.** Signed session cookies (itsdangerous `URLSafeTimedSerializer`) rather than JWTs. JWTs require token revocation infrastructure to invalidate on logout; signed cookies with a server-side secret can be invalidated simply by rotating the secret. For a single-server app, the tradeoff is straightforward.

## Deploying

WorkLog deploys to Railway as one web service plus PostgreSQL, defined in `.railway/railway.ts`. Migrations run before each deploy. See [docs/deploy.md](docs/deploy.md) for the one-time setup (production GitHub App, secrets, cost limits) and a smoke test.

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

Tests use in-memory SQLite with GitHub and Anthropic stubbed, so they need no network, API keys, or Postgres.

## CLI usage

The pipeline also runs as a standalone CLI without the web app:

```bash
# Full pipeline — fetch, summarize, save to DB
python3 scripts/run_pipeline.py owner/repo

# Fetch only — writes pull_requests.json
python3 scripts/fetch.py owner/repo

# Summarize only — reads pull_requests.json, writes summaries.json
python3 scripts/summarize.py
```

The CLI requires `GITHUB_TOKEN` and `ANTHROPIC_API_KEY` in `.env`. Set `LLM_PROVIDER=local` (with `LOCAL_BASE_URL`, optionally `LOCAL_MODEL`) to use a local LLM such as LM Studio instead; `ANTHROPIC_API_KEY` is then not needed.

## Limitations and next steps

- **Single process.** The nightly scheduler and the job threads run inside the web process, so run one worker/replica; scaling out means moving jobs to a queue and a separate worker.
- **GitHub only.** Bitbucket and Jira are possible later sources; the facts and tailoring steps don't depend on GitHub.
- **Checks are heuristics.** Unverified numbers, technology names, and scope words are flagged, but not every inaccurate claim can be caught. Read bullets before using them.
- **Local models are less reliable than Claude Sonnet** at following the writing rules; they're best for development.

## License

MIT (see [LICENSE](LICENSE)).
