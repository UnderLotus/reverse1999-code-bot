# Changelog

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
