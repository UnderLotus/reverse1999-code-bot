# Synology DSM Docker Deployment

Deploy `r1999-code-bot` via DSM Container Manager Project (`compose.yaml`).

```text
r1999-code-bot container (static Go binary on scratch, ~15 MB, no inbound port)
  ├─ Built-in scheduler (CYCLE_INTERVAL_HOURS, default 6h)
  ├─ Sources: Facebook FetchRSS (TW), Wikiru JP (JP),
  │           Reddit r/Reverse1999Codes via Arctic Shift (GL), Bahamut (TW/JP/GL)
  └─ Persistent SQLite volume mounted at /app/data
```

## 1. Directory layout

```text
<project-root>/
├── data/          # persistent SQLite database (compatible with Python v2 DB)
├── repo/          # git clone
├── .env           # untracked deployment secrets
└── compose.yaml
```

## 2. Clone and configure `.env`

```bash
cp <project-root>/repo/.env.example <project-root>/.env
```

Required values:

| Variable | Example |
| --- | --- |
| `LLM_PRIMARY_BASE_URL` | `https://your-openai-compatible-endpoint/v1` |
| `LLM_PRIMARY_API_KEY` | `your_primary_api_key` |
| `LLM_PRIMARY_MODEL` | `your_model_name` |
| `FACEBOOK_FETCHRSS_FEED_URL` | `https://fetchrss.com/feed/<your-feed-id>.rss` |
| `BLUESKY_HANDLE` | `your-handle.bsky.social` |
| `BLUESKY_APP_PASSWORD` | `your_app_password` |

Keep `PUBLISH_DRY_RUN=true` for initial verification.

## 3. Compose file & start

```yaml
services:
  r1999-code-bot:
    build:
      context: <project-root>/repo
      dockerfile: Dockerfile
    image: r1999-code-bot
    pull_policy: build
    container_name: r1999-code-bot
    restart: unless-stopped
    env_file:
      - <project-root>/.env
    volumes:
      - <project-root>/data:/app/data
```

Start or rebuild:

```bash
cd <project-root>
docker compose up -d --build
docker logs --tail 100 r1999-code-bot
```

## 4. Verify & go live

Because the container runs a static Go binary on `scratch` (no shell/Python inside), inspect the mounted SQLite database directly from the NAS host:

```bash
sqlite3 <project-root>/data/r1999_codes.db \
  "SELECT id, status, posts_collected, codes_inserted, error FROM pipeline_runs ORDER BY id DESC LIMIT 3;"
sqlite3 <project-root>/data/r1999_codes.db \
  "SELECT publish_state, COUNT(*) FROM extracted_codes GROUP BY publish_state;"
sqlite3 <project-root>/data/r1999_codes.db \
  "SELECT status, substr(request_text, 1, 120) FROM publish_attempts ORDER BY id DESC LIMIT 2;"
```

Pre-live checklist:

- [ ] `pipeline_runs` shows `status='done'` with no unexpected `*_source_unavailable` errors.
- [ ] First-run snapshots from sources without prior checkpoints are tagged `publish_state='baseline_suppressed'`.
- [ ] `llm_post_completions` is populated for processed posts.
- [ ] Formatted `dry_run` preview (in logs or `publish_attempts`) looks clean and within Bluesky's 300-grapheme limit.
- [ ] `.env` stays outside the repo and uses a Bluesky App Password.

Switch `PUBLISH_DRY_RUN=false` in `<project-root>/.env` and recreate the container:

```bash
cd <project-root>
docker compose up -d --force-recreate
```

## 5. Upgrade & backup

```bash
mkdir -p <project-root>/backups
cp <project-root>/data/r1999_codes.db <project-root>/backups/r1999_codes_$(date +%Y%m%d).db

cd <project-root>/repo && git pull --ff-only
cd <project-root> && docker compose up -d --build
```

The Go binary reads and writes the existing v2 SQLite schema and checkpoints directly—keep your existing `r1999_codes.db` file when upgrading from the Python version.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `reddit_source_unavailable` | Test Arctic Shift reachability from NAS egress, or set `ENABLE_REDDIT=false` (Bahamut still covers GL). |
| `bahamut_source_unavailable` | Switch `BAHAMUT_FETCH_PROVIDER=desktop_html` for direct fallback, or `ENABLE_BAHAMUT=false`. |
| Bluesky auth error | Confirm `BLUESKY_APP_PASSWORD` is an App Password, not the account login password. |
| `.env` edits not applied | Recreate the container (`docker compose up -d --force-recreate`). |
