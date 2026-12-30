# R1999 Code Bot

[繁體中文](README_TW.md)

Monitors public *Reverse: 1999* redemption-code sources, extracts active codes with an LLM, deduplicates them in SQLite, and posts updates to Bluesky.

Want code notifications without hosting it yourself? Follow [@r1999-code-kanban.bsky.social](https://bsky.app/profile/r1999-code-kanban.bsky.social).

## Architecture

```text
Sources (4-source topology)
  ├─ TW: Facebook (FetchRSS) + Bahamut fixed thread
  ├─ JP: Wikiru JP + Bahamut fixed thread
  └─ GL: Reddit (r/Reverse1999Codes via Arctic Shift JSON API) + Bahamut fixed thread
        ↓
Normalization → Source-batched LLM extraction (OpenAI-compatible)
        ↓
SQLite dedup (authority-ranked provenance), expiry parsing & resume state
        ↓
Unified Step 7 publish planner → Bluesky formatter & publisher
```

- **Health policy**: A single source outage records `*_source_unavailable` while other sources continue advancing their checkpoints. A server fails health (`server_health_fail`) only when both its dedicated source and Bahamut fail in the same cycle.
- **Publishing**: Step 0 recovers unfinished extractions only; Step 6 marks expired codes; Step 7 plans and publishes pending backlog + new codes in a single pass. Codes valid across multiple servers appear under each server (`TW`, `JP`, `GL`).
- **Cold-start safety**: First snapshots from sources with no checkpoint are tagged `baseline_suppressed` so historical codes are not posted as new.

## Quick start

Requires Go 1.26+ (pure-Go SQLite, no CGO required).

```bash
cp .env.example .env
# Load .env into your shell / supervisor, then verify offline:
go test -race ./...
PUBLISH_DRY_RUN=true go run ./cmd/r1999bot
```

The bot reads process environment variables directly (it does not auto-load `.env`). Keep `PUBLISH_DRY_RUN=true` until you have verified logs, SQLite rows, and formatted output.

## Configuration

See [`.env.example`](.env.example) for the complete list. The required variables for live operation:

| Variable | Purpose |
| --- | --- |
| `LLM_PRIMARY_BASE_URL` / `LLM_PRIMARY_API_KEY` / `LLM_PRIMARY_MODEL` | Required OpenAI-compatible extraction endpoint (`LLM_FALLBACK_*` optional). |
| `FACEBOOK_FETCHRSS_FEED_URL` | TW Facebook FetchRSS feed URL. |
| `PUBLISH_DRY_RUN` | Default `true`; set `false` for live Bluesky posting. |
| `BLUESKY_HANDLE` / `BLUESKY_APP_PASSWORD` | Required only when `PUBLISH_DRY_RUN=false`. |

Common optional overrides:

| Variable | Default |
| --- | --- |
| `DB_PATH` | `data/r1999_codes.db` |
| `CYCLE_INTERVAL_HOURS` | `6` |
| `ENABLE_FACEBOOK` / `ENABLE_BAHAMUT` / `ENABLE_WIKIRU` / `ENABLE_REDDIT` | `true` |
| `BAHAMUT_FETCH_PROVIDER` | `jina_reader` (`desktop_html` for direct rollback) |
| `REDDIT_FEED_URLS` | Arctic Shift JSON endpoint for `r/Reverse1999Codes` (also accepts Atom XML) |
| `PUBLISH_MAX_BATCHES_PER_CYCLE` | `1` (overflow defers to next cycle) |

## Docker

```bash
docker build -t r1999-code-bot .
mkdir -p ./data
docker run --rm \
  --env-file .env \
  -e DB_PATH=/app/data/r1999_codes.db \
  -v "$(pwd)/data:/app/data" \
  r1999-code-bot
```

For Synology DSM Compose deployment, see [`docs/deploy-synology-dsm.md`](docs/deploy-synology-dsm.md).

## Testing

```bash
go test -race -count=1 ./...
go vet ./...
```

## Repository map

| Path | Role |
| --- | --- |
| `cmd/r1999bot/` | Main entrypoint, scheduler loop, graceful shutdown |
| `internal/config/` | Environment loading and validation |
| `internal/domain/` | Domain types, source authority, short labels, health policy, same-cycle reconciliation |
| `internal/collector/` | Facebook, Bahamut, Wikiru JP, Reddit GL collectors and shared Jina/HTTP helpers |
| `internal/llm/` | Source-aware prompts, lossless chunking/batching, OpenAI-compatible HTTP client |
| `internal/bluesky/` | 300-grapheme formatter, publish planner, UTF-8 facets, ATProto HTTP publisher |
| `internal/store/` | SQLite schema (compatible with v2 DB), transactions, expiry parser, checkpoints |
| `internal/pipeline/` | Extraction persistence, cold-start promotion, main cycle orchestrator |
| `docs/` | Deployment guide and architecture decisions |

## License

MIT — see [`LICENSE`](LICENSE).
