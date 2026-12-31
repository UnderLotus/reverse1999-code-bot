# Changelog

## Unreleased

## v3.0.2 — 2026-12-31

### English

#### Added

- Added optional `LLM_PRIMARY_REASONING_EFFORT` and `LLM_FALLBACK_REASONING_EFFORT` settings (`none`, `minimal`, `low`, `medium`, `high`) to control thinking/reasoning per endpoint (`reasoning` on OpenRouter, standard `reasoning_effort` on OpenAI-compatible endpoints) and raised capability probe `max_tokens` for reasoning-enabled endpoints so startup probes do not truncate to empty content.

### 繁體中文

#### 新增

- 新增選用環境變數 `LLM_PRIMARY_REASONING_EFFORT` 與 `LLM_FALLBACK_REASONING_EFFORT`（支援 `none`、`minimal`、`low`、`medium`、`high`），可分別控制主／備援模型的思考強度（OpenRouter 端點對應 `reasoning` 物件，一般 OpenAI 相容端點送標準 `reasoning_effort`），並提高開啟思考端點的啟動探測 `max_tokens` 以避免被截成空內容。

## v3.0.1 — 2026-12-31

### English

#### Fixed

- Extracted visible main-body (`#body`) DOM content directly from Wikiru JP HTML (with Jina HTML fallback), excluding site chrome (`#menubar`, `#footer` dynamic convert-time) and `hidden`/`display: none` collapsed archive blocks so `semantic_sha` stays stable and the LLM receives a compact single-chunk payload with active tables and recent comments intact.

#### Changed

- Added multi-arch (`linux/amd64`, `linux/arm64`) GitHub Actions GHCR build workflow (`.github/workflows/docker.yml`) triggered on `release` and `v*` tags, with native Buildx cross-compilation in `Dockerfile`.

### 繁體中文

#### 修正

- Wikiru JP 採集改為優先直連抓 HTML（Jina HTML 備援）並從主文 DOM 容器（`#body`）渲染可視內容，排除側邊欄、頁尾動態載入秒數與 `hidden`/`display: none` 折疊歷史表，同時保留現行碼表與即時留言；讓 `semantic_sha` 穩定不再每輪空轉，且單次輸入縮減為單一 LLM chunk。

#### 變更

- 新增 GitHub Actions 多架構（`linux/amd64`、`linux/arm64`）GHCR 映像自動建置流程（`.github/workflows/docker.yml`），監聽 `release` 分支與 `v*` tag，並調整 `Dockerfile` 支援原生交叉編譯。

## v3.0.0 — 2026-12-30

### English

#### Changed

- Rewrote the entire bot in Go (`cmd/r1999bot`, `internal/*`) with pure-Go SQLite (`modernc.org/sqlite`, no CGO required) and a static `scratch` Docker image (~15 MB).
- Preserved all v2 runtime invariants: 4-source topology, source-authority and provenance reconciliation, 3-state cold-start baseline suppression with same-cycle promotion, expiry parsing, and 300-grapheme Bluesky publishing.
- Pre-warmed the Go dependency cache layer in `Dockerfile` before copying application source to speed up rebuilds.

#### Fixed

- Stopped HTTP redirect loops immediately (self-redirects and chains exceeding 10 redirects) without retrying.

#### Removed

- Removed the Python runtime, helper scripts, pytest/ruff configuration, and `release_identity.json` (version, commit, and build timestamp are now injected via Go `-ldflags` in `Dockerfile`).

#### Upgrade notes

- Existing v2 `r1999_codes.db` SQLite databases and checkpoints work directly with the Go binary; back up `data/r1999_codes.db` before upgrading.

### 繁體中文

#### 變更

- 將整個機器人改寫為 Go（`cmd/r1999bot`、`internal/*`），使用純 Go SQLite（`modernc.org/sqlite`，不需 CGO）並打包為靜態 `scratch` Docker 映像（約 15 MB）。
- 完整保留 v2 核心行為：4 來源拓樸、來源權威排序與 provenance 記錄、三態冷啟動 baseline 抑制與同輪升級、期限解析，以及 300 grapheme Bluesky 發布流程。
- 在 `Dockerfile` 複製程式碼前預先建立 Go 相依套件快取層，加速後續重建。

#### 修正

- HTTP 轉址遇到自我重導向或超過 10 跳時立即中止，不再重試。

#### 移除

- 移除 Python 執行程式、輔助腳本、pytest/ruff 設定與 `release_identity.json`（版本、commit 與建置時間改由 `Dockerfile` 的 Go `-ldflags` 注入）。

#### 升級說明

- 既有 v2 `r1999_codes.db` SQLite 資料庫與 checkpoint 可直接相容；升級前建議先備份 `data/r1999_codes.db`。

## v2.0.0 — 2026-12-09

### English

#### Changed

- Simplified source topology to 4 active sources: TW (Facebook FetchRSS + Bahamut), JP (Wikiru JP + Bahamut), and GL (Reddit `r/Reverse1999Codes` via Arctic Shift JSON API + Bahamut).
- Rewrote expiry parsing to take range end dates (`7/27~8/2`, `5/25-5/31`), handle Dec→Jan rollover, convert ISO-8601 and named/UTC offsets to SQLite UTC timestamps, and compare via `datetime()`.
- Unified publishing into a single-pass Step 7 planner that always runs (even when 0 new posts are collected), preserves multi-server codes per server (`TW → JP → GL`), and accepts pure Japanese/Chinese codes.
- Persisted three-state cold-start baseline identity and `ingested_run_id` on `raw_posts` so LLM retries preserve baseline status without suppressing same-cycle non-baseline observations.
- Preserved Bahamut's 3-column HTML table structure (`| code | 更新日 | 兌換期限 |`, ignoring HTML comments) and aligned `BAHAMUT_SYSTEM_PROMPT` to emit one item per code row, preventing `*...` remarks (such as `*週一補給福利`) or `更新日` dates from being extracted as codes or expiry hints.

#### Fixed

- `_parse_db_timestamp()` now respects explicit timezone offsets in ISO timestamps instead of overwriting them as UTC.

#### Removed

- Removed Twitter/Nitter, Fandom GL, and Pocket Tactics collectors, prompts, checkpoints, config keys, and legacy fixtures.
- Removed the cold-start `[Health Check OK]` Bluesky posting path (`ENABLE_COLD_START_HEALTH_POST`).

#### Upgrade notes

- Existing SQLite databases migrate automatically on startup (`raw_posts.baseline_suppressed_reason`, `raw_posts.ingested_run_id`), and legacy provenance rows remain readable.
- Removed environment variables (`ENABLE_TWITTER`, `ENABLE_FANDOM`, `ENABLE_POCKETTACTICS`, `ENABLE_COLD_START_HEALTH_POST`, etc.) are ignored if left in `.env`; see `.env.example` for the current 4-source configuration (`ENABLE_REDDIT`, `REDDIT_FEED_URLS`).

### 繁體中文

#### 變更

- 精簡為 4 個低阻力來源：TW（Facebook FetchRSS + 巴哈姆特）、JP（Wikiru JP + 巴哈姆特）、GL（Reddit `r/Reverse1999Codes` via Arctic Shift JSON API + 巴哈姆特）。
- 重寫過期時間解析：日期區間一律取結束日（`7/27~8/2`、`5/25-5/31`）、處理跨年 `M/D`、支援 ISO-8601 與命名/UTC 時區轉存為 SQLite UTC 時間並以 `datetime()` 比對。
- 統一改為單次 Step 7 發布流程（即使當輪 0 篇新文仍會處理既有待發佇列）、移除跨服吞碼（`TW → JP → GL` 各服獨立保留），並支援純中日文序號。
- 在 `raw_posts` 持久化三態 baseline 標記與 `ingested_run_id`，確保 LLM 重試保留歷史貼文的 baseline 身分，且同輪非 baseline 來源補跑成功時能正常恢復發文資格。
- 保留巴哈姆特 HTML 3 欄表格結構（`| code | 更新日 | 兌換期限 |`，忽略 HTML 註解）並調整 `BAHAMUT_SYSTEM_PROMPT` 為同一列一碼一筆，避免將 `*週一補給福利` 等備註或 `更新日` 誤抽為序號或到期日。

#### 修正

- `_parse_db_timestamp()` 現在會正確保留 ISO 時間戳中的明確時區偏移，不再覆寫為 UTC。

#### 移除

- 移除 Twitter/Nitter、Fandom GL 與 Pocket Tactics 的採集器、prompt、checkpoint、環境變數與舊 fixtures。
- 移除冷啟動 `[Health Check OK]` Bluesky 發文路徑（`ENABLE_COLD_START_HEALTH_POST`）。

#### 升級注意

- 既有 SQLite 資料庫會在啟動時自動遷移（新增 `raw_posts.baseline_suppressed_reason`、`raw_posts.ingested_run_id`），歷史 provenance 紀錄維持可讀。
- 舊環境變數（`ENABLE_TWITTER`、`ENABLE_FANDOM`、`ENABLE_POCKETTACTICS`、`ENABLE_COLD_START_HEALTH_POST` 等）若仍留在 `.env` 會被自動忽略；現行 4 來源設定請參考 `.env.example`（含 `ENABLE_REDDIT`、`REDDIT_FEED_URLS`）。

## v1.5.2 — 2026-08-24

### English

#### Changed

- Wikiru JP and Pocket Tactics GL change detection now hashes an envelope-free semantic body instead of the full Jina response (`jina_reader.extract_markdown_body`). Volatile Jina envelope metadata no longer triggers an emit + LLM extraction on unchanged pages. The raw-response sha is still recorded for audit.
- Bluesky rate limiting now reads the durable `publish_attempts` table instead of process memory: the min-interval check uses the latest live success row, and the hourly limit counts distinct `provider_post_id` values.
- Fandom GL now uses the MediaWiki API with desktop HTML fallback only. The Jina Reader leg was removed — production logs showed `jina_challenge_response` on nearly every cycle while the API kept succeeding.

#### Fixed

- A container restart no longer skips rate-limit checks for the first post.
- Composite batches covering N codes now count as ONE post toward the hourly limit instead of N.
- Legacy raw-sha checkpoints (Wikiru / PocketTactics) migrate to the semantic gate silently when the stored raw snapshot is byte-identical — no one-time false emit after upgrade.

#### Upgrade notes

- First cycle after upgrading: legacy checkpoints are migrated automatically; no operator action needed. Deployments that intend to disable X/Twitter must set `ENABLE_TWITTER=false` in their environment.

### 繁體中文

#### 變更

- Wikiru JP 與 Pocket Tactics GL 的 change detection 改為對「剝除 Jina envelope 的語意正文」做 hash（共用 `jina_reader.extract_markdown_body`），不再雜湊整份 Jina response。envelope metadata 波動不會再在頁面未變時觸發 emit 與 LLM 抽取；raw response sha 仍保留供稽核。
- Bluesky rate limit 改以持久的 `publish_attempts` 表為準，不再依賴 process memory：min-interval 取最近一筆 live success；hourly limit 以不同 `provider_post_id` 計數。
- Fandom GL 改為僅使用 MediaWiki API 搭配 desktop HTML fallback。Jina Reader leg 已移除——production log 幾乎每個 cycle 都是 `jina_challenge_response`，而 API 一直正常。

#### 修正

- 容器重啟後，第一篇發文不再繞過 rate-limit 檢查。
- 涵蓋 N 個 code 的 composite batch 現在對 hourly limit 只算 1 篇 post，而非 N 篇。
- 舊版 raw-sha checkpoint（Wikiru / PocketTactics）在儲存的 raw 快照完全一致時會靜默遷移到 semantic gate——升級後不會多發一次誤判。

#### 升級注意

- 升級後第一個 cycle 會自動遷移舊 checkpoint，不需操作。要停用 X/Twitter 的部署請在環境變數設定 `ENABLE_TWITTER=false`。

## v1.5.1 — 2026-08-21

### English

#### Changed

- Modernized type annotations to PEP 604 / 585 / 695 syntax (`X | None`, builtin generics, inline type parameters) and sorted imports across the codebase. No runtime behavior change.
- Added a repo-local Ruff configuration (`ruff.toml`, main-only) and cleared all core lint findings in runtime and tests.

#### Fixed

- `run_cycle()` no longer swallows `KeyboardInterrupt` / `SystemExit` raised mid-cycle: the fail-closed return moved out of the `finally` block via an internal control-flow exception. Pipeline run finalization and raw-data cleanup still execute on every exit path.
- Bahamut title-date resolution and expiry validation now use plain calendar `date` values instead of naive datetimes; stored timestamps are unchanged.
- Interrupted cycles (`KeyboardInterrupt` / `SystemExit`) now finalize `pipeline_runs` as failed with the interrupt type recorded; the exception still propagates to the caller.

#### Upgrade notes

- Python 3.12+ is now required (PEP 695 generics in the retry helper). The published Docker image already runs `python:3.12-slim`; no other upgrade step is needed.

### 繁體中文

#### 變更

- 型別標註全面現代化（PEP 604 / 585 / 695：`X | None`、內建泛型、行內型別參數），並整理全專案 import 排序。無執行行為變化。
- 新增 repo-local Ruff 設定（`ruff.toml`，僅存在 main），並清空 runtime 與 tests 的全部核心 lint findings。

#### 修正

- `run_cycle()` 不再吞掉 cycle 中途的 `KeyboardInterrupt` / `SystemExit`：fail-closed 回傳移出 `finally` 區塊（改以內部控制流例外承載）。所有離開路徑仍會完成 pipeline_runs 收尾與 raw data 清理。
- 巴哈姆特標題日期解析與到期日驗證改用純日曆 `date`，不再建構 naive datetime；既有時間戳語意不變。
- 中斷的 cycle（`KeyboardInterrupt`／`SystemExit`）現在會將 `pipeline_runs` 收尾為 failed 並記錄中斷類型；例外仍會向外傳播。

#### 升級注意

- 現在需要 Python 3.12+（retry helper 使用 PEP 695 泛型）。公開 Docker image 已運行 `python:3.12-slim`；無其他升級步驟。

## v1.5.0 — 2026-08-21

### English

#### Changed

- All configured-source posts now go directly to source-batched LLM extraction; batches split only at the existing post/token limits.
- Web collectors use raw-content checkpoints only. Structural source/floor normalization remains, but collector code recognition no longer controls whether content reaches the LLM.
- Wikiru, Fandom, Pocket Tactics, and mixed-server Bahamut use source-aware semantic prompts; model/provider selection remains operator-configured.
- Oversized source documents now use overlapping lossless chunks instead of head/tail or single-prefix truncation.
- LLM responses use a strict JSON field/type/enum contract without deterministic code-shape, substring, language, separator, or server rewriting.

#### Fixed

- Tightened coarse-filter code shapes so ordinary English/CJK text, hashtags, and URL tokens no longer pass through overlapping signals; preserved digit, contextual CJK, and code-positioned PascalCase recall.
- Added cycle-local Nitter cooldown for 429, transport failures, and 5xx responses; account pacing now runs after failures as well as successes, and an enabled single-instance setup is warned about.
- Removed the lossy Facebook incremental cap: all visible posts after a checkpoint, including history-gap recovery, are processed before advancing. History gaps now emit a stable `facebook_history_gap` marker.
- Clean release startup identity can now resolve from a bounded generated manifest without `.git` or manually repeated NAS build arguments.
- Empty-cycle and empty-publish logs now distinguish source degradation and avoid duplicate queue messages.
- LLM batches now require exact input-post coverage; lossless chunks remain resumable until every chunk succeeds and persistence records generic durable completion.
- Vision extraction merges into text no-code rows, and trusted raw-post URLs/source authority plus image metadata survive persistence.
- Shared Jina transport enforces its body bound while streaming and preserves Pocket Tactics freshness metadata when Jina omits article timestamps.
- Twitter incremental collection processes every visible post newer than its checkpoint; the lossy incremental post-count cap was removed.
- Startup now probes the configured primary and fallback models independently, records each response-format mode for the process, and avoids repeating capability 404/400 probes for every batch.
- Fandom, Pocket Tactics, and Bahamut now keep independent Jina/direct checkpoint slots; legacy flat hashes migrate only when the observed transport is validated, and malformed checkpoint JSON fails closed.
- Formatter cold-start health now has bounded runtime fixtures when production images exclude `tests/`, avoiding a false startup failure on an empty publish queue.

#### Removed

- Removed deterministic redemption-code parsers, parser completion markers, and post-LLM regex/separator repair gates.
- Removed the lossy `FACEBOOK_INCREMENTAL_LIMIT` setting; stale deployment values are ignored.

#### Upgrade notes

- No new environment variable is required. Keep the existing SQLite database; schema updates and transport-slot checkpoint migration happen automatically.
- The first successful observation on a transport without its own slot may intentionally replay that source once. Existing Jina and direct hashes are no longer compared across transports.
- Startup performs one bounded response-format capability probe per configured primary/fallback endpoint. Models without structured-output support automatically use prompt JSON plus local contract validation.
- The removed parser modules and deterministic post-LLM repair helpers are no longer available to out-of-repo imports.

### 繁體中文

#### 變更

- 所有已設定來源的貼文都直接進入依來源 batching 的 LLM extraction；只在既有篇數或 token 上限拆 batch。
- Web collector 只以原始內容 checkpoint 判斷是否有變更；保留來源／樓層結構正規化，但不再用 collector code recognition 決定內容能否進 LLM。
- Wikiru、Fandom、Pocket Tactics 與 mixed-server Bahamut 使用 source-aware semantic prompt；模型與 provider 仍完全由 operator 設定。
- 超長來源文件改用具重疊且不漏內容的 chunk，不再只保留頭尾或單一前綴。
- LLM response 僅套用嚴格 JSON 欄位／型別／enum contract，不再 deterministic 重寫 code shape、substring、語言、separator 或 server。

#### 修正

- 收緊 coarse filter code shape，普通英文／CJK、hashtag 與 URL token 不再因重疊 signal 通過，同時保留數字碼、具兌換 context 的 CJK code 與 code-positioned PascalCase recall。
- Nitter 對 429、transport failure 與 5xx 加入 cycle-local cooldown；失敗 account 之間也會 pacing，啟用但未設定 fallback 時會警告。
- 移除會漏文的 Facebook incremental cap；checkpoint 後及 history-gap recovery 的所有可見貼文都會在 checkpoint 推進前處理，並記錄穩定 `facebook_history_gap` marker。
- Clean release startup identity 可從 bounded generated manifest 解析，不需要 `.git` 或每次在 NAS 重填 build arguments。
- Empty cycle 與 empty publish log 現在會區分 source degradation，且不再重複 queue 訊息。
- Startup 會分別探測目前設定的 primary 與 fallback model，於 process 內記錄各自的 response-format mode，不再每個 batch 重複送出 capability 404/400 probe。
- Fandom、Pocket Tactics 與 Bahamut 分別保存 Jina/direct checkpoint slot；舊 flat hash 只綁定第一次驗證成功的 transport，malformed checkpoint JSON 會 fail closed。
- Production image 排除 `tests/` 時，formatter cold-start health 改用 bounded runtime fixture，避免 publish queue 為空時誤報 startup failure。

#### 移除

- 移除 deterministic 兌換碼 parsers、parser completion markers，以及 LLM 後的 regex／separator repair gates。
- 移除會造成漏文的 `FACEBOOK_INCREMENTAL_LIMIT`；既有部署中的殘留值會被忽略。

#### 升級注意事項

- 不需要新增環境變數。保留既有 SQLite database；schema 更新與 transport-slot checkpoint migration 會自動執行。
- 尚未建立獨立 slot 的 transport，第一次成功觀察時可能刻意重跑該來源一次；Jina 與 direct hash 不再跨 transport 比較。
- Startup 會對 primary／fallback endpoint 各執行一次 bounded response-format capability probe；不支援 structured output 的模型會自動使用 prompt JSON 與本地 contract validation。
- 已移除的 parser modules 與 deterministic post-LLM repair helpers 不再提供給 repo 外部 import。

## v1.4.0 — 2026-08-18

### English

#### Changed

- Split the run-cycle logic out of `main.py` into a new `pipeline/` package (publication planning, extraction persistence) with `storage/checkpoints.py` for checkpoint serialization; `main.py` now orchestrates the extracted stages.
- Unified fresh-cycle and resume publication planning behind one planner so cross-server composite batches and per-server fallback behavior are decided in a single place.
- Moved checkpoint serialization out of `CodeBot` into `storage/checkpoints.py`; the module now resolves the database lazily at call time.
- Hardened the lazy `_db()` resolver in `storage/checkpoints.py` and `pipeline/extraction_persistence.py`: the modules now fall back to a real import when `storage` has not been imported yet, so they work standalone instead of raising `KeyError`/`AttributeError` depending on call-site import order.

#### Removed

- Removed three dead legacy environment keys from `config.py` and `.env.example`: `TWITTER_COLD_START_LIMIT`, `TWITTER_INCREMENTAL_LIMIT`, `TWITTER_FETCH_RETRIES`. No code read them; collectors use the `NITTER_*` variants. `TWITTER_FETCH_DELAY_SECONDS` and `TWITTER_ACCOUNTS` are unchanged and still live.
- Removed the legacy formatter APIs (`format_bluesky_post`, `format_tweet`, `format_composite_post`) and their tests; no in-repo caller remained.

#### Upgrade notes

- No environment, schema, or database migration is required. Removing the three dead `TWITTER_*` keys is optional; stale values in an existing `.env` are ignored.
- This is a minor release: the legacy formatter API removal is a breaking change for out-of-repo scripts that imported those functions. The release branch remains a clean runtime snapshot (tests, scripts, and internal docs stay on `main`).

### 繁體中文

#### 變更

- 將 run-cycle 邏輯從 `main.py` 拆分至新的 `pipeline/` 套件（publication planning、extraction persistence），checkpoint 序列化移至 `storage/checkpoints.py`；`main.py` 現在只負責編排已拆分的階段。
- 統一 fresh-cycle 與 resume 的 publication planning，cross-server composite batch 與 per-server fallback 行為現在由單一 planner 決定。
- 將 checkpoint 序列化移出 `CodeBot` 至 `storage/checkpoints.py`；模組現在於呼叫時才惰性解析資料庫。
- 強化 `storage/checkpoints.py` 與 `pipeline/extraction_persistence.py` 的惰性 `_db()` resolver：當 `storage` 尚未被 import 時會退回真實 import，模組可獨立運作，不再因呼叫端 import 順序而拋 `KeyError`/`AttributeError`。

#### 移除

- 從 `config.py` 與 `.env.example` 移除三個沒有讀取者的 legacy 環境變數：`TWITTER_COLD_START_LIMIT`、`TWITTER_INCREMENTAL_LIMIT`、`TWITTER_FETCH_RETRIES`。collector 使用的是 `NITTER_*` 變數；`TWITTER_FETCH_DELAY_SECONDS` 與 `TWITTER_ACCOUNTS` 維持不變且仍在使用。
- 移除 legacy formatter API（`format_bluesky_post`、`format_tweet`、`format_composite_post`）及其測試；repo 內已無 caller。

#### 升級注意事項

- 不需要新增環境設定、schema 或 database migration。移除三個死 `TWITTER_*` key 是選配；既有 `.env` 中的殘留值會被忽略。
- 此為 minor release：legacy formatter API 移除對 repo 外部 import 這些函式的 script 是 breaking change。release 分支維持精簡 runtime 快照定位（tests、scripts 與內部文件保留在 `main`）。

## v1.3.3 — 2026-08-10

### English

#### Fixed

- Made Bahamut baseline-delta text a lossless parser codec so multiple new rows retain their boundaries, order, and per-code expiry metadata instead of being concatenated or dropped.
- Added exact parser/render round-trip validation at the baseline filter boundary; any future representation drift now fails closed before checkpoint advancement.
- Refreshed filtered-post content hashes and added per-server baseline/emitted row counts for recovery diagnostics.
- Corrected expired-queue and parser/LLM attribution metrics, and replaced the unbounded Bahamut checkpoint dump with a concise operational summary.
- Documented metadata-aware Docker builds so production startup identity no longer defaults to `unknown` when the deployment command is followed.

#### Upgrade notes

- No environment, schema, or database migration is required.
- Keep the existing SQLite database and Bahamut checkpoint. The first successful cycle can recover codes still present in the maintained first-floor list without replaying migration-baseline codes.
- If an existing deployment env file was copied from an older `.env.example`, remove its active `R1999_RELEASE_VERSION`, `R1999_GIT_COMMIT`, and `R1999_BUILD_TIMESTAMP` lines before recreating the container; otherwise they override the image metadata.

### 繁體中文

#### 修正

- 將 Bahamut baseline delta 文字改為無損 parser codec，讓多筆新碼保留各自的 row boundary、順序及期限資訊，不再被串成一筆或因總長超限而丟棄。
- 在 baseline filter 邊界加入完整 parser/render round-trip 驗證；未來若表示格式漂移，會在 checkpoint 推進前 fail-closed。
- 同步更新過濾後 post 的 content hash，並新增各 server baseline／emitted row 數量日誌，方便復原診斷。
- 修正 expired queue 與 parser／LLM 歸屬統計，並以精簡 operational summary 取代無上限的 Bahamut checkpoint dump。
- 補齊帶有 build metadata 的 Docker 部署指令，依文件部署時 startup identity 不再預設為 `unknown`。

#### 升級注意事項

- 不需要新增環境設定、schema 或 database migration。
- 保留現有 SQLite database 與 Bahamut checkpoint。第一次成功 cycle 會追回仍存在於首樓維護清單中的兌換碼，同時不重播 migration baseline 舊碼。
- 若現有部署 env file 是從舊版 `.env.example` 複製，recreate container 前請刪除其中啟用中的 `R1999_RELEASE_VERSION`、`R1999_GIT_COMMIT`、`R1999_BUILD_TIMESTAMP`；否則它們會覆蓋 image metadata。

## v1.3.2 — 2026-07-30

### English

#### Changed

- Unified the fresh-cycle and resume parser-primary decision paths behind one side-effect-free dispatch helper while retaining source-specific Wikiru, Fandom, Pocket Tactics, Facebook, and LLM fallback behavior.
- Moved deterministic parser completion markers behind successful canonical-row and provenance persistence in both fresh and resume paths.
- Made the two live LLM tests explicitly opt-in with `-m integration`; the default suite performs no live network requests and reports them as deselected rather than permanently skipped.
- Consolidated redundant round-specific, Docker, Bluesky facet, legacy E2E, and test-of-test machinery into smaller canonical behavior tests.

#### Fixed

- Prevented a persistence fault from leaving a parser-handled marker that could hide an uncommitted post from the next resume cycle.
- Removed stale imports and retired obsolete Twitter-fixture and Bahamut RSS integration coverage whose production paths no longer exist.
- Aligned unified-dispatch test names and documentation with the exact callable, first-parameter, and outcome-key contracts the assertions prove.

#### Upgrade notes

- No environment, schema, or database migration is required; keep the existing SQLite database and deployment configuration.
- Run the offline/default suite with `python -m pytest -q`. Run real LLM integration checks only when credentials and network access are intentionally available: `python -m pytest tests/test_integration.py -m integration -v`.

### 繁體中文

#### 變更

- 將 fresh cycle 與 resume 的 parser-primary 判斷收斂至同一個無副作用 dispatch helper，同時保留 Wikiru、Fandom、Pocket Tactics、Facebook 各自的來源語意與 LLM fallback 行為。
- Fresh 與 resume 路徑都改為先成功持久化 canonical row 與 provenance，再寫入 deterministic parser completion marker。
- 兩個真實 LLM 測試改為使用 `-m integration` 明確選用；預設測試不會發出 live network request，並以 deselected 取代永久 skipped。
- 將重複的 round-specific、Docker、Bluesky facet、舊 E2E 與 test-of-test machinery 收斂成較小的 canonical behavior tests。

#### 修正

- 避免 persistence fault 留下 parser-handled marker，導致尚未提交的 post 在下一輪 resume 被錯誤略過。
- 移除 stale imports，並刪除 production path 已不存在的 Twitter fixture 與 Bahamut RSS integration coverage。
- 讓 unified-dispatch 測試名稱與說明精確對應 assertions 真正證明的 callable、first parameter 與 outcome keys 契約。

#### 升級注意事項

- 不需要新增環境設定、schema 或 database migration；保留既有 SQLite database 與部署設定。
- 離線／預設測試使用 `python -m pytest -q`。只有在明確提供 credentials 與 network access 時，才執行真實 LLM integration：`python -m pytest tests/test_integration.py -m integration -v`。

## v1.3.1 — 2026-07-30

### English

#### Added

- Added one bounded startup identity record with release, commit, build timestamp, and active Bahamut provider metadata.
- Added UTF-8-correct Bluesky hashtag facets across every live publishing path without changing formatter text.

#### Changed

- Pocket Tactics checkpointing now separates canonical active-code semantics from dynamic raw-page observations, suppressing repeated non-semantic warnings while preserving fail-closed freshness handling.
- Docker build metadata now aligns runtime release identity with OCI version, revision, and creation labels.

#### Fixed

- Completed deterministic Bahamut resume posts are marked only after canonical rows and provenance are durable, preventing the same legacy posts from being reprocessed every cycle.
- Restored the Docker runtime `WORKDIR` contract for the scheduler entrypoint.
- Strengthened regression evidence for resume persistence, cycle isolation, and clean-image startup behavior.

#### Upgrade notes

- No database rebuild or migration command is required; keep the existing v1.3.0 SQLite database.
- Build images with explicit `R1999_RELEASE_VERSION`, `R1999_GIT_COMMIT`, and `R1999_BUILD_TIMESTAMP` values to make startup identity fully observable.

### 繁體中文

#### 新增

- 新增一次性的有界啟動識別紀錄，包含 release、commit、build timestamp 與啟用中的 Bahamut provider。
- 所有正式 Bluesky 發布路徑都會建立 UTF-8 byte offset 正確的 hashtag facets，且不改變原有 formatter 文字。

#### 變更

- Pocket Tactics checkpoint 改為分離 canonical active-code 語意與動態 raw page observation，壓低非語意頁面變動造成的重複警告，同時保留 freshness fail-closed。
- Docker build metadata 會將 runtime release identity 與 OCI version、revision、created labels 對齊。

#### 修正

- Bahamut deterministic resume 只會在 canonical rows 與 provenance 完整持久化後寫入完成標記，避免相同 legacy posts 每輪重算。
- 修復 scheduler entrypoint 的 Docker runtime `WORKDIR` 契約。
- 強化 resume persistence、cycle isolation 與 clean-image startup 的 regression evidence。

#### 升級注意事項

- 不需要重建資料庫或執行額外 migration command；保留既有 v1.3.0 SQLite 資料庫。
- 建置 image 時明確傳入 `R1999_RELEASE_VERSION`、`R1999_GIT_COMMIT` 與 `R1999_BUILD_TIMESTAMP`，即可完整觀測啟動版本識別。

## v1.3.0 — 2026-07-28

### English

#### Added

- Added Pocket Tactics as an attributable GL supplemental source.
- Added deterministic Facebook parsing and cross-source provenance records.
- Added source-authority-aware, same-cycle reconciliation.
- Added Jina Reader transport for the canonical Bahamut `Co.php` first-floor raw HTML route.

#### Changed

- Bahamut now validates a unique `section#post_13937` and descendant `article#cf13937` before parsing.
- Code identity is now case-insensitive per `(code, server)` in SQLite.
- Bahamut checkpoints now use provider-independent semantic code payloads instead of raw HTML identity alone.
- Existing v1.2.1 checkpoints migrate into a bounded, monotonic baseline without republishing historical codes.
- Wikiru, Fandom, Bahamut, and Pocket Tactics use deterministic parser-first ingestion where applicable.

#### Fixed

- Reconciled legacy case collisions without losing publish attempts or provenance.
- Prevented lower-authority sources from overwriting coherent canonical expiry metadata.
- Prevented source-order changes, provider switches, temporary code disappearance, and later restoration from causing duplicate publishing.
- Added strict fail-closed handling for malformed checkpoint envelopes, invalid DOM identity, oversized reader bodies, challenge pages, and transport failures.
- Fixed Fandom current-section completeness and Pocket Tactics cold-start/resume behavior.
- Isolated tests from the production SQLite database and added production DB SHA drift guards.
- Replaced volatile fixed-code live verification with structural and current-content checks.

#### Upgrade notes

- Keep the existing v1.2.1 SQLite database; do not recreate it.
- The first successful Bahamut cycle migrates the legacy checkpoint and publishes nothing from the absorbed baseline.
- `BAHAMUT_FETCH_PROVIDER=desktop_html` remains available as a degraded rollback path.

#### Known non-blocking issues

- Legacy deterministic Bahamut resume rows may be reprocessed on each cycle without DB growth or republishing: [#1](https://github.com/UnderLotus/reverse1999-code-bot/issues/1).
- Startup build/version identity is not logged yet: [#2](https://github.com/UnderLotus/reverse1999-code-bot/issues/2).

### 繁體中文

#### 新增

- 新增 Pocket Tactics，作為可歸屬的 GL 補充來源。
- 新增 Facebook deterministic parser 與跨來源 provenance 記錄。
- 新增依來源權威處理的同輪 reconciliation。
- 新增 Jina Reader，讀取 Bahamut canonical `Co.php` 首樓 raw HTML。

#### 變更

- Bahamut 會先驗證唯一 `section#post_13937` 與其 descendant `article#cf13937`，再進行解析。
- SQLite code 身分改為每個 `(code, server)` 大小寫不敏感。
- Bahamut checkpoint 改用 provider-independent semantic code payload，不再只依賴 raw HTML identity。
- v1.2.1 checkpoint 會遷移成有界且 monotonic 的 baseline，不重發歷史碼。
- Wikiru、Fandom、Bahamut 與 Pocket Tactics 在適用處改採 deterministic parser-first ingestion。

#### 修正

- 合併舊 DB 的大小寫碰撞時，保留 publish attempts 與 provenance。
- 低權威來源不再覆蓋 canonical row 的一致期限資訊。
- 來源順序改變、provider 切換、code 暫時消失後恢復，都不再造成重複發布。
- 對損壞的 checkpoint envelope、錯誤 DOM identity、超大 response、challenge page 與 transport failure 採 fail-closed。
- 修正 Fandom current-section 完整性與 Pocket Tactics cold-start／resume 行為。
- 測試與 production SQLite DB 隔離，並加入 production DB SHA drift guard。
- Live verifier 不再依賴會過期的固定兌換碼，改驗結構與當前內容。

#### 升級注意事項

- 保留原本的 v1.2.1 SQLite DB，不要砍掉重建。
- Bahamut 第一次成功 cycle 會遷移 legacy checkpoint，吸收進 baseline 的歷史碼不會發布。
- `BAHAMUT_FETCH_PROVIDER=desktop_html` 仍可作為降級 rollback 路徑。

#### 已知非阻斷問題

- 舊 Bahamut deterministic resume rows 可能每輪重算，但不會增加 DB 或重發：[Issue #1](https://github.com/UnderLotus/reverse1999-code-bot/issues/1)。
- Process startup 尚未輸出 build／版本識別：[Issue #2](https://github.com/UnderLotus/reverse1999-code-bot/issues/2)。
