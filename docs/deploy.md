# Deploying WorkLog to Railway

WorkLog runs as one web service plus PostgreSQL on Railway, defined in
[`.railway/railway.ts`](../.railway/railway.ts) (Railway's infrastructure-as-code;
`railway.json` is deprecated and new services can't use it).

What the config sets up:

- **`web`**: built from GitHub `main` by Railpack (Python from `requirements.txt`,
  version from `.python-version`), started with `python serve.py`, which reads `$PORT`.
  `python -m alembic upgrade head` runs before each deploy; a failed migration stops it.
  Healthcheck `/health`. **One replica**: the nightly scheduler and the job threads
  live in the web process.
- **`postgres`**: a Railway-managed database; `DATABASE_URL` is wired into `web`.
- **Variables**: `LLM_PROVIDER=anthropic`, `TAILOR_DAILY_LIMIT=20`, a Railway-generated
  `SESSION_SECRET_KEY`. Everything else secret is set by hand (below) and marked
  `preserve()` in the file, so it never lives in git.

Railway doesn't read `.railway/` when it deploys; changes to it are applied with
`railway config apply`.

## One-time setup

### 1. Tools

```bash
brew install railway node
cd .railway && npm install && cd ..   # the config's TypeScript package (Railway reads the .ts file with Node)
railway login
railway link --project worklog --environment production
```

Give Railway's GitHub app access to `yoonchung/worklog` (Railway dashboard → account →
GitHub), so it can build from the repo.

### 2. Preview, then create the services

```bash
railway config plan      # read-only preview
railway config apply     # shows the plan again and asks before changing anything
```

On the existing `worklog` project, the plan also **deletes** the July 2026 leftovers
(`Postgres` database and `worklog` service). Their data is outdated and the schema predates
migrations, so the new database starts empty.

### 3. A public URL

```bash
railway domain --service web    # generates https://<something>.up.railway.app
```

Use that URL below as `https://APP_URL`.

### 4. Production GitHub App

Separate from the local `worklog-github-app` (one App has one setup URL). Create it at
<https://github.com/settings/apps/new>:

| Setting | Value |
|---|---|
| GitHub App name | unique, e.g. `WorkLog` (users see it when installing) |
| Homepage URL | `https://APP_URL` |
| Callback URL | `https://APP_URL/auth/callback` |
| Expire user authorization tokens | ✅ |
| Request user authorization (OAuth) during installation | ☐ |
| Setup URL | `https://APP_URL/repos`, **Redirect on update** ✅ |
| Webhook → Active | ☐ |
| Repository permissions | **Pull requests: Read-only** (Metadata: Read-only is automatic). Nothing else. |
| Where can it be installed | **Any account** |

Then generate a client secret.

### 5. Secrets and settings

Set them on the `web` service. `--stdin` keeps secret values out of your shell history.

```bash
# Encrypts stored GitHub tokens. Never change it after users sign in.
.venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())" \
  | railway variable set FERNET_KEY --stdin --service web

railway variable set ANTHROPIC_API_KEY --stdin --service web          # paste the key, Enter, Ctrl-D
railway variable set GITHUB_APP_CLIENT_SECRET --stdin --service web   # same
railway variable set GITHUB_APP_CLIENT_ID=<client id> --service web
railway variable set GITHUB_APP_SLUG=<slug from github.com/apps/<slug>> --service web
railway variable set GITHUB_REDIRECT_URI=https://APP_URL/auth/callback --service web
railway variable set CONTACT_EMAIL=<address for the Contact links> --service web
```

`GITHUB_REDIRECT_URI` being `https://` also turns on `Secure` cookies.

### 6. Cost guardrails

- **Anthropic Console → Limits**: set a monthly spend limit for the API key.
- **Railway**: on the Trial plan, deployments stop when the credit runs out. On Hobby,
  set a cap, e.g. `railway usage limit set --target workspace --hard 10`.

## Deploying

Merge to `main`; Railway builds and deploys it (migrations run first).

Smoke test after each deploy:

1. `curl https://APP_URL/health` → `{"status":"ok"}`
2. Landing page loads; **Sign in with GitHub** goes to the production App.
3. Choose a repo on GitHub → back on `/repos`, connect it, **Sync**.
4. **Tailor** a version; check the bullets and the coverage checklist.
5. `railway logs --service web` shows no errors.

## Changing the infrastructure

Edit `.railway/railway.ts`, run `railway config plan`, then `railway config apply`.
Any service or database missing from the file is deleted on apply, so review the plan.
