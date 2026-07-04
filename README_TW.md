# R1999 Code Bot

[English](README.md)

R1999 Code Bot 會監控公開的《重返未來：1999》兌換碼來源，擷取可能的兌換碼，在 SQLite 中去重，並把新碼發布到 Bluesky。它適合長期自動運作，也可以用 dry-run mode 在本機驗證。

如果你只是想定期收到兌換碼，不需要自己架。追蹤這個長期自動運作的 Bluesky 帳號即可：https://bsky.app/profile/r1999-code-kanban.bsky.social

## 運作方式

```text
公開來源
  ├─ Nitter RSS：GL / JP 啟用來源
  ├─ Facebook FetchRSS：TW 啟用來源
  ├─ 巴哈姆特固定兌換碼集中串：TW / JP / GL fallback
  ├─ Wikiru JP 兌換碼頁：JP 補充來源
  └─ Fandom Promotional Code 頁：GL 補充來源
        ↓
正規化 → 粗篩 → deterministic parser / optional LLM extraction
        ↓
SQLite 去重與 resume state
        ↓
Bluesky 格式化與發布
```

Source health 以來源層級判斷。Wikiru 或 Fandom 失效只記為補充來源失效，不等於官方伺服器失敗。只有 active source 與相對應的巴哈姆特 fallback 同時不可用時，才視為該伺服器失敗。

## 快速開始

需求：Python 3.12+、Python 內建 `sqlite3`，以及 `requirements.txt` 中的套件。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env
python -m pytest -q
PUBLISH_DRY_RUN=true python main.py
```

程式讀取 process environment variables。它不會自動載入 `.env`；請在啟動 Python 前，用 shell、process manager、Docker 或其他 supervisor 載入設定。

## 設定

所有部署專屬值都應放在環境變數。不要提交本機 `.env`、資料庫、logs 或真實 credentials。

常用設定：

| Variable | 用途 |
| --- | --- |
| `DB_PATH` | SQLite database path；預設 `data/r1999_codes.db`。 |
| `NITTER_PRIMARY_BASE_URL` / `NITTER_FALLBACK_BASE_URLS` | GL / JP 收集用 Nitter RSS base URL。 |
| `FACEBOOK_FETCHRSS_FEED_URL` | TW Facebook source 的 FetchRSS feed URL。 |
| `BAHAMUT_THREAD_URL` | 固定巴哈姆特兌換碼集中串 URL。 |
| `WIKIRU_PAGE_URL` | JP Wikiru 兌換碼頁。 |
| `FANDOM_GL_PAGE_URL` / `FANDOM_GL_API_URL` | GL Fandom 頁面 / MediaWiki API 來源。 |
| `LLM_PRIMARY_*` / `LLM_FALLBACK_*` | Optional OpenAI-compatible extraction models。 |
| `PUBLISH_DRY_RUN` | live posting 前保持 `true`。 |
| `BLUESKY_HANDLE` / `BLUESKY_APP_PASSWORD` | 只有 live Bluesky publishing 需要。 |
| `CYCLE_INTERVAL_HOURS` | Scheduler interval；預設 6 小時。 |

若要 live posting，先確認 database、logs 與 formatted output，再把 `PUBLISH_DRY_RUN=false`。

## 常用指令

以 dry-run mode 啟動排程 bot：

```bash
PUBLISH_DRY_RUN=true python main.py
```

執行離線 fixture smoke test，不發 network、LLM 或 live publishing：

```bash
PUBLISH_DRY_RUN=true \
DB_PATH=$(mktemp -t r1999_pipeline.XXXXXX.sqlite3) \
python scripts/run_pipeline_once.py \
  --fixture tests/fixtures/real/normalized_posts_20260531.json
```

檢查 formatter output：

```bash
python scripts/health_check_formatter.py --server TW --verbose
python scripts/health_check_formatter.py --server TW --json
```

執行測試：

```bash
python -m pytest -q
```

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

第一次驗證請保持 `PUBLISH_DRY_RUN=true`。SQLite database 應放在 persistent mounted data directory。

## Repository map

| Path | 用途 |
| --- | --- |
| `main.py`, `main_policy.py` | Scheduler、pipeline orchestration、health 與 checkpoint policy。 |
| `collectors/` | Nitter、Facebook、Bahamut、Wikiru、Fandom collectors 與 deterministic parsers。 |
| `filters/` | Multilingual coarse-filter signals。 |
| `llm/` | Optional OpenAI-compatible fine-filter extraction 與 batching。 |
| `publisher/` | Bluesky formatting 與 publishing。 |
| `storage/` | SQLite schema 與 database access。 |
| `scripts/` | Fixture capture、offline smoke tests、diagnostics 與 cleanup helpers。 |
| `tests/` | Unit、regression、fixture 與 integration tests。 |
| `docs/` | Deployment notes、specs 與 audit records。 |

## 安全與隱私

- 不要把 `.env`、local databases、logs、caches、generated support bundles 或真實 credentials 放進 git。
- Live publishing 請使用 Bluesky App Passwords；不要儲存 account password。
- FetchRSS feed URLs、LLM endpoints、model names、API keys 與 Bluesky credentials 都是 deployment-specific values。
- `.env.example` 必須只保留 placeholder，且可安全公開。

## 致謝

感謝公開巴哈姆特集中串維護者、wiki contributors 與 Nitter project。這些公開來源讓 cross-source validation 成為可能。

## License

MIT。請參閱 `LICENSE`。
