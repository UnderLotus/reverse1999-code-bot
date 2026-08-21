# R1999 Code Bot — Synology DSM Docker deployment guide

This guide describes a generic DSM Container Manager deployment. Replace every placeholder path and secret value with your own local settings. Do not commit the filled-in `.env` file.

## Overview

```text
DSM Container Manager Project
  └─ r1999-code-bot container
       ├─ built-in scheduler (`CYCLE_INTERVAL_HOURS`, default 6 hours)
       ├─ Nitter RSS: GL / JP active source
       ├─ Facebook FetchRSS: TW active source
       ├─ Bahamut fixed main-floor article: TW / JP / GL unified fallback
       ├─ SQLite database mounted at /app/data
       └─ no public inbound port required
```

Use Container Manager Project / docker compose rather than the manual Container UI. Compose keeps environment and volume settings reviewable and repeatable.

## 1. Prepare directories

Create a project directory and a data directory in a DSM shared folder. Example placeholders:

```bash
<project-root>/
<project-root>/data/
<project-root>/repo/
```

- `repo/`: cloned project source, used to build the Docker image.
- `data/`: persistent SQLite data mounted into the container.

## 2. Clone and build

```bash
cd <project-root>
git clone --branch release <your-repository-url> repo
cd repo
docker build -t r1999-code-bot .
```

The clean `release` branch includes `VERSION` and generated
`release_identity.json`. A plain NAS rebuild therefore emits the release
version, source revision, and deterministic source timestamp without `.git`
or manually repeated build arguments. Explicit `R1999_*` values remain
available only as optional overrides.

If the DSM account cannot access the Docker socket, use the DSM-supported privilege flow for Docker commands or adjust the account's Container Manager permissions.

## 3. Create the environment file

Create an untracked deployment env file outside the repository, for example:

```bash
<project-root>/.env
```

Start from the public placeholder file:

```bash
cp <project-root>/repo/.env.example <project-root>/.env
```

Build identity overrides are intentionally absent from `.env.example`.
Do not add the three `R1999_*` metadata names to the runtime env file unless
an override of the release manifest is intentional.

The primary LLM endpoint is required for extraction; the fallback endpoint is optional and remains operator-configured. On every process start, each configured endpoint/model is probed independently with a bounded JSON request. The selected `json_schema`, `json_object`, or plain mode is logged and retained only for that process, so capability changes are re-evaluated after a restart.

Required values for a live deployment:

| Variable | Description | Placeholder example |
|---|---|---|
| `LLM_PRIMARY_BASE_URL` | OpenAI-compatible LLM API endpoint | `https://your-openai-compatible-endpoint/v1` |
| `LLM_PRIMARY_API_KEY` | LLM API key | `your_primary_api_key` |
| `LLM_PRIMARY_MODEL` | LLM model name | `your_model_name` |
| `FACEBOOK_FETCHRSS_FEED_URL` | TW Facebook FetchRSS feed URL | `https://fetchrss.com/feed/<your-feed-id>.rss` |
| `BLUESKY_HANDLE` | Bluesky publishing handle | `your-handle.bsky.social` |
| `BLUESKY_APP_PASSWORD` | Bluesky App Password | `your_app_password` |

Keep `PUBLISH_DRY_RUN=true` for the first run. Switch to `false` only after logs, database writes, and post formatting have been checked.

## 4. Compose deployment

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

Then start the project:

```bash
cd <project-root>
docker compose up -d
```

## 5. First verification

Inspect logs:

```bash
docker logs --tail 100 r1999-code-bot
```

Expected dry-run behavior:

```text
R1999 Code Bot starting
Cycle 1: collecting...
Publisher: dry-run, not posting
Cycle complete. Next run in 6 hours.
```

Check the database:

```bash
docker exec -it r1999-code-bot sqlite3 /app/data/r1999_codes.db
.tables
SELECT COUNT(*) FROM raw_posts;
SELECT COUNT(*) FROM extracted_codes;
.exit
```

## 6. Maintenance

Update source and rebuild:

```bash
cd <project-root>/repo
git pull --ff-only
docker build -t r1999-code-bot .

cd <project-root>
docker compose up -d --force-recreate
```

Back up the database before destructive maintenance:

```bash
mkdir -p <project-root>/backups
cp <project-root>/data/r1999_codes.db <project-root>/backups/r1999_codes_$(date +%Y%m%d).db
```

Raw-payload and LLM-attempt retention cleanup runs automatically at the end of every cycle. The optional `scripts/cleanup_raw_data.py` wrapper exists only on the development branch; the public release image intentionally excludes development scripts.

## Transport checkpoint migration

The existing checkpoint row is retained. Fandom, Pocket Tactics, and Bahamut store `jina` and `direct` evidence in `cursor_json.transport_slots`; only the transport that completed validation and durable raw ingestion advances its slot. A legacy flat hash is bound to the first validated transport only. Review `transport=... slot=...` log fields after the first fallback or provider switch.

## Troubleshooting

| Problem | Check |
|---|---|
| Container restarts immediately | `docker logs r1999-code-bot`; missing required env values are the most common cause. |
| `MissingEnvError` | Fill `LLM_PRIMARY_*`, `FACEBOOK_FETCHRSS_FEED_URL`, and live Bluesky values if live publishing is enabled. |
| LLM connection failure | Confirm the endpoint is reachable from the DSM host and is OpenAI-compatible. |
| Facebook source has no data | Confirm the FetchRSS feed URL is reachable from the DSM host. |
| Bluesky post failure | Confirm `BLUESKY_APP_PASSWORD` is an App Password, not the account login password. |
| Env changes not applied | Recreate the compose project with `docker compose up -d --force-recreate`. |
| No disk space | Clean unused Docker images / containers and inspect the mounted data directory size. |

## Pre-live checklist

- [ ] Docker image `r1999-code-bot` builds successfully.
- [ ] Env file is outside the repository and contains no committed secrets.
- [ ] `LLM_PRIMARY_BASE_URL`, `LLM_PRIMARY_API_KEY`, and `LLM_PRIMARY_MODEL` are set.
- [ ] `FACEBOOK_FETCHRSS_FEED_URL` is set to the deployer's own feed URL.
- [ ] `PUBLISH_DRY_RUN=true` first-run logs are healthy.
- [ ] Database tables, including `llm_post_completions`, are created in the mounted data directory.
- [ ] First snapshots from evergreen-page sources are baseline-suppressed; later cycles show durable LLM completion only after persistence.
- [ ] Post format is checked before switching `PUBLISH_DRY_RUN=false`.
