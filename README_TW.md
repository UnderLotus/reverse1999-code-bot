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
  ├─ Fandom Promotional Code 頁：GL 補充來源
  └─ Pocket Tactics codes 頁：GL 可歸屬攻略來源
        ↓
正規化 → 粗略資格判斷 → 依來源 batching 的 LLM extraction
        ↓
SQLite 去重與 resume state
        ↓
Bluesky 格式化與發布
```

Source health 以來源層級判斷。Wikiru、Fandom 或 Pocket Tactics 失效只記為補充來源失效，不等於官方伺服器失敗。只有 active source 與相對應的巴哈姆特 fallback 同時不可用時，才視為該伺服器失敗。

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
| `BAHAMUT_THREAD_URL` | 固定巴哈姆特兌換碼集中串 URL（僅顯示用；Jina Reader 路徑鎖定 canonical Co 單一樓層 route）。 |
| `BAHAMUT_FETCH_PROVIDER` | `jina_reader`（預設，raw HTML）或 `desktop_html`（舊版 rollback）。 |
| `BAHAMUT_JINA_MAX_BODY_BYTES` | Jina 響應上限；超過會 fail-closed（預設 1048576）。 |
| `BAHAMUT_JINA_READER_BASE_URL` | Jina Reader 入口網址（預設 `https://r.jina.ai`）。 |
| `WIKIRU_PAGE_URL` | JP Wikiru 兌換碼頁。 |
| `FANDOM_GL_PAGE_URL` / `FANDOM_GL_API_URL` | GL Fandom 頁面 / MediaWiki API 來源。 |
| `POCKETTACTICS_URL` / `ENABLE_POCKETTACTICS` | GL Pocket Tactics 可歸屬攻略來源與啟用開關。 |
| `LLM_PRIMARY_*` / `LLM_FALLBACK_*` | Primary OpenAI-compatible extraction endpoint 必填；fallback optional。 |
| `PUBLISH_DRY_RUN` | live posting 前保持 `true`。 |
| `BLUESKY_HANDLE` / `BLUESKY_APP_PASSWORD` | 只有 live Bluesky publishing 需要。 |
| `CYCLE_INTERVAL_HOURS` | Scheduler interval；預設 6 小時。 |

Process 啟動時，bot 會對已設定的 primary 與 fallback model 分別送出 bounded capability probe，並在該 process 內記錄其 `json_schema`、`json_object` 或 plain-JSON mode；不會記錄 credentials 或 response content。

若要 live posting，先確認 database、logs 與 formatted output，再把 `PUBLISH_DRY_RUN=false`。

## Transport-specific checkpoint

Fandom、Pocket Tactics 與 Bahamut 會在既有 SQLite checkpoint row 內分別保存 `jina` 與 `direct` slot。每輪只更新本輪實際成功且被採用的 transport，不會平常同時 fetch 兩邊。第一次切換到尚未完成過的 transport 可能安全地重跑一次。舊版 flat hash 只在第一次驗證成功時綁定到當下 transport，不會複製到兩個 slot；malformed v2 checkpoint JSON 會 fail closed 且保留原始 bytes。

## 巴哈姆特 Jina 傳輸

巴哈姆特來源會透過 Jina Reader 讀取 canonical `Co.php?bsn=75028&sn=13937` 首樓路徑。Bot 不需登入，會驗證預期 DOM identity，且只解析首樓。

- **信任邊界：**Jina Reader 是 upstream trust root。Bot 不驗 origin signature，也無法偵測 accepted article 內部被注入的內容。
- **Fail-closed：**DOM identity 錯誤、challenge page、transport failure、損壞的 checkpoint state，或 response 超過 `BAHAMUT_JINA_MAX_BODY_BYTES` 時，都不會推進 checkpoint。
- **升級：**保留現有 database。長青頁來源的 cold-start baseline 仍會抑制發布；LLM extraction 只有在資料持久化成功後才記為完成，既有 LLM attempt rows 只在 DB 初始化時一次性 backfill。
- **驗證與 rollback：**部署後先檢查一次 dry-run checkpoint。可用 `BAHAMUT_FETCH_PROVIDER=desktop_html` 降級回滾，或用 `ENABLE_BAHAMUT=false` 停用來源。

## 常用指令

執行離線的預設測試。Live external integration tests 會被排除，且不會發出 network request：

```bash
python -m pytest -q
```

只有在明確提供所需 credentials 與 network access 時，才執行兩個真實 LLM integration tests：

```bash
python -m pytest tests/test_integration.py -m integration -v
```

以 dry-run mode 啟動排程 bot：

```bash
PUBLISH_DRY_RUN=true python main.py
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

Clean release 產物包含 `release_identity.json`，一般 Docker build 不需要 identity build arguments；未生成 manifest 的開發 checkout 會將 metadata 顯示為 `unknown`。

第一次驗證請保持 `PUBLISH_DRY_RUN=true`。SQLite database 應放在 persistent mounted data directory。

## Repository map

| Path | 用途 |
| --- | --- |
| `main.py`, `main_policy.py` | Scheduler、pipeline orchestration、health 與 checkpoint policy。 |
| `collectors/` | Nitter、Facebook、Bahamut、Wikiru、Fandom、Pocket Tactics 的採集與來源正規化。 |
| `filters/` | Multilingual coarse-filter signals。 |
| `llm/` | Primary 必填、fallback optional 的 OpenAI-compatible extraction 與 batching。 |
| `publisher/` | Bluesky 格式化與 publishing。 |
| `storage/` | SQLite schema 與 database access。 |
| `docs/` | Deployment notes。 |

## 安全與隱私

- 不要把 `.env`、local databases、logs、caches、generated support bundles 或真實 credentials 放進 git。
- Live publishing 請使用 Bluesky App Passwords；不要儲存 account password。
- FetchRSS feed URLs、LLM endpoints、model names、API keys 與 Bluesky credentials 都是 deployment-specific values。
- `.env.example` 必須只保留 placeholder，且可安全公開。

## 致謝

感謝公開巴哈姆特集中串維護者、wiki contributors、Pocket Tactics 與 Nitter project。這些公開來源讓 cross-source validation 成為可能。

## License

MIT。請參閱 `LICENSE`。
