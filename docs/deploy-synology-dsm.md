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
git clone <your-repository-url> repo
cd repo
R1999_RELEASE_VERSION=v1.3.3
R1999_GIT_COMMIT="$(git rev-parse HEAD)"
R1999_BUILD_TIMESTAMP="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
docker build \
  --build-arg R1999_RELEASE_VERSION="$R1999_RELEASE_VERSION" \
  --build-arg R1999_GIT_COMMIT="$R1999_GIT_COMMIT" \
  --build-arg R1999_BUILD_TIMESTAMP="$R1999_BUILD_TIMESTAMP" \
  -t r1999-code-bot .
```

Set `R1999_RELEASE_VERSION` to the release being deployed. These build
arguments populate both the OCI image labels and the bounded
`[startup-identity]` log line.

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

Build identity is intentionally absent from `.env.example`. Do not add the
three `R1999_*` metadata names to this runtime env file: they would override
the values baked into the image by the build command above.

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
git pull
R1999_RELEASE_VERSION=v1.3.3
R1999_GIT_COMMIT="$(git rev-parse HEAD)"
R1999_BUILD_TIMESTAMP="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
docker build \
  --build-arg R1999_RELEASE_VERSION="$R1999_RELEASE_VERSION" \
  --build-arg R1999_GIT_COMMIT="$R1999_GIT_COMMIT" \
  --build-arg R1999_BUILD_TIMESTAMP="$R1999_BUILD_TIMESTAMP" \
  -t r1999-code-bot .

cd <project-root>
docker compose up -d --force-recreate
```

Back up the database before destructive maintenance:

```bash
mkdir -p <project-root>/backups
cp <project-root>/data/r1999_codes.db <project-root>/backups/r1999_codes_$(date +%Y%m%d).db
```

Clean old raw-payload / LLM-attempt records after backup:

```bash
docker exec -it r1999-code-bot python scripts/cleanup_raw_data.py
```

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
- [ ] Database tables are created in the mounted data directory.
- [ ] Post format is checked before switching `PUBLISH_DRY_RUN=false`.
