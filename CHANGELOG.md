# Changelog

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
