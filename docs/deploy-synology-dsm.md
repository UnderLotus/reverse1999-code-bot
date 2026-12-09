# Synology DSM Docker Deployment

Deploy `r1999-code-bot` via DSM Container Manager Project (`compose.yaml`).

```text
r1999-code-bot container (no inbound port required)
  ├─ Built-in scheduler (CYCLE_INTERVAL_HOURS, default 6h)
  ├─ Sources: Facebook FetchRSS (TW), Wikiru JP (JP),
  │           Reddit r/Reverse1999Codes via Arctic Shift (GL), Bahamut (TW/JP/GL)
  └─ Persistent SQLite volume mounted at /app/data
```

## 1. Directory layout

Create a project folder on a DSM shared folder:

```text
<project-root>/
├── data/          # persistent SQLite database
├── repo/          # git clone (release branch)
├── .env           # untracked deployment secrets
└── compose.yaml
```

## 2. Clone and build

```bash
cd <project-root>
git clone --branch release <your-repository-url> repo
cd repo
docker build -t r1999-code-bot .
```

The `release` branch includes `VERSION` and `release_identity.json`, so plain `docker build` populates startup build metadata without `.git` or build args.

## 3. Configure `.env`

```bash
cp <project-root>/repo/.env.example <project-root>/.env
```

Fill in the required values:

| Variable | Example |
| --- | --- |
| `LLM_PRIMARY_BASE_URL` | `https://your-openai-compatible-endpoint/v1` |
| `LLM_PRIMARY_API_KEY` | `your_primary_api_key` |
| `LLM_PRIMARY_MODEL` | `your_model_name` |
| `FACEBOOK_FETCHRSS_FEED_URL` | `https://fetchrss.com/feed/<your-feed-id>.rss` |
| `BLUESKY_HANDLE` | `your-handle.bsky.social` |
| `BLUESKY_APP_PASSWORD` | `your_app_password` |

Keep `PUBLISH_DRY_RUN=true` for initial verification.

## 4. Compose file & start

Create `<project-root>/compose.yaml`:

```yaml
services:
  r1999-code-bot:
    image: r1999-code-bot
    container_name: r1999-code-bot
    restart: unless-stopped
    env_file:
      - <project-root>/.env
    volumes:
      - <project-root>/data:/app/data
```

Start the container:

```bash
cd <project-root>
docker compose up -d
docker logs --tail 100 r1999-code-bot
```

## 5. Verify & go live

Inspect the SQLite DB after the first cycle (uses Python's built-in `sqlite3`, since the slim image does not ship the `sqlite3` CLI):

```bash
docker exec -i r1999-code-bot python - <<'PY'
import sqlite3
conn = sqlite3.connect("/app/data/r1999_codes.db")
print("runs:", conn.execute("SELECT id, status, posts_collected, codes_inserted, error FROM pipeline_runs ORDER BY id DESC LIMIT 3").fetchall())
print("states:", conn.execute("SELECT publish_state, COUNT(*) FROM extracted_codes GROUP BY publish_state").fetchall())
print("llm_completions:", conn.execute("SELECT COUNT(*) FROM llm_post_completions").fetchone()[0])
print("dry_run_preview:", conn.execute("SELECT status, substr(request_text, 1, 120) FROM publish_attempts ORDER BY id DESC LIMIT 2").fetchall())
PY
```

Pre-live checklist:

- [ ] `pipeline_runs` shows `status='done'` with no unexpected `*_source_unavailable` errors.
- [ ] First-run snapshots from sources without prior checkpoints are tagged `publish_state='baseline_suppressed'` (not queued as new).
- [ ] `llm_post_completions` is populated for processed posts.
- [ ] Formatted `dry_run` preview (in logs or `publish_attempts`) looks clean and within Bluesky's 300-grapheme limit.
- [ ] `.env` stays outside the repo and uses a Bluesky App Password.

Switch `PUBLISH_DRY_RUN=false` in `<project-root>/.env` and recreate the container:

```bash
cd <project-root>
docker compose up -d --force-recreate
```

## 6. Upgrade & backup

```bash
mkdir -p <project-root>/backups
cp <project-root>/data/r1999_codes.db <project-root>/backups/r1999_codes_$(date +%Y%m%d).db

cd <project-root>/repo && git pull --ff-only && docker build -t r1999-code-bot .
cd <project-root> && docker compose up -d --force-recreate
```

Schema and checkpoint migrations (including Bahamut `jina`/`direct` transport slots and `raw_posts` baseline columns) run automatically on startup. Keep the existing database file.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Container restarts with `MissingEnvError` | Verify `LLM_PRIMARY_*`, `FACEBOOK_FETCHRSS_FEED_URL`, and Bluesky creds (when `PUBLISH_DRY_RUN=false`). |
| `reddit_source_unavailable` | Test Arctic Shift reachability from NAS egress, or set `ENABLE_REDDIT=false` (Bahamut still covers GL). |
| `bahamut_source_unavailable` | Switch `BAHAMUT_FETCH_PROVIDER=desktop_html` for direct fallback, or `ENABLE_BAHAMUT=false`. |
| Bluesky auth error | Confirm `BLUESKY_APP_PASSWORD` is an App Password, not the account login password. |
| `.env` edits not applied | Run `docker compose up -d --force-recreate`. |
