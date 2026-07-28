"""
main_policy.py
================

P3-A 輕量 policy helper 拆分。

來自 `docs/final-audit-report.md` D3 修復方向：

> `main.py` 負擔過重，建議輕量重構。專案是小功能專案，
> 不應過度工程化。優先拆出會降低維護風險的 policy
> helper，例如 source health / fallback 判定、LLM resume retry 判定、
> checkpoint update policy。合理重複可以保留；不要為了
> 形式化 DRY 把流程拆得難讀。

本檔對 `main.py` 中三個 high-risk 決策位置提供 **純函形 (pure function)** 版本，
取代原本嵌在 `_update_checkpoints` 與 `run_cycle()` finally 區塊的 inline 邏輯：

1. **source health / fallback 判定** — 來源獨立成功狀態 →
   `source_unavailable` tag 清單。
2. **server-level health fail 判定** — 上游 + fallback 同時失效才升級為
   `server_health_fail`。
3. **pipeline status 判定** — 在何種組合下 `pipeline_runs.status` 應記為
   `failed`（F2 合約 + P1-C fallback-aware + P1-A 警報）。
4. **checkpoint update policy** — 每個來源各自推進，不以其他來源
   失敗為條件 (audit F2 / D1)。

**不** 負責：

* 任何 LLM retry / resume 邏輯（那些生活在 `llm/fine_filter.py` 與
  `storage/db.py::get_coarse_passed_unprocessed()`，並在 P1-A 進一步已拆出
  `_update_llm_fail_streak`）。
* checkpoint 讀寫等 DB I/O（那些生活在 `CodeBot._save_*_checkpoint`）。
* 針對已通過審計的 behavior 任何改變。本檔是 **refactor
  only**，出口與輸入符號均與原進程完全一致。

**不引入**：

* 循環 import（main.py → main_policy；main_policy 不借 main 也不借 config）。
* 記錄器、時間、偵測、I/O 。本模組是他們的輸入前累
  擴充，不代替他們。
"""

from typing import Any, Optional

# ── source_unavailable tag 常量 ────────────────────────────────────────────────
# P1-C / P1-D：這些 tag 同時寫入 `pipeline_runs.source_unavailable` 與
# `error` 人類可讀列。在本模組定義唯一來源，
# main.py / tests 以 import 取得同一字串，以免多處修改令
# tag 不一致。

TAG_TWITTER_SOURCE_UNAVAILABLE = "twitter_source_unavailable"
TAG_FACEBOOK_SOURCE_UNAVAILABLE = "facebook_source_unavailable"
TAG_BAHAMUT_SOURCE_UNAVAILABLE = "bahamut_source_unavailable"
# t_80117418: t_89f6418c 後續 — Wikiru JP 與 Fandom GL 為主流程新接
# 入的兩條「補充來源」（per docs/research_v1_improvements.md §主題 3 §6
# 與 Step 6-7）。Wikiru / Fandom 與 Nitter / Facebook 並非互為
# upstream+fallback pair：Wikiru 是 JP 的補充；Fandom 是 GL 的補充；
# Nitter / Facebook 才是各 server 的 upstream；Bahamut 才是跨 server
# fallback。因此這兩個來源的失效不升級為 server-level health fail —
# 它們是 optional 補充，down 只代表少一條資料源，但對應 server
# 仍可從 Nitter / Bahamut 取到碼。
TAG_WIKIRU_SOURCE_UNAVAILABLE = "wikiru_source_unavailable"
TAG_FANDOM_SOURCE_UNAVAILABLE = "fandom_source_unavailable"
# t_e99d6284: Pocket Tactics GL is the Bahamut-replacement
# attributable-guide source. Same shape as Wikiru / Fandom —
# optional supplementary source, NOT a server-upstream / fallback
# pair. Its unavailability records ``pockettactics_source_unavailable``
# but does NOT upgrade to server-level health fail.
TAG_POCKETTACTICS_SOURCE_UNAVAILABLE = "pockettactics_source_unavailable"
# 以下兩個為 fallback-aware server-level tag，只在上游 + fallback
# 同時失效時才會出現。
TAG_NITTER_AND_BAHAMUT_UNAVAILABLE = "nitter_and_bahamut_unavailable"
TAG_FACEBOOK_AND_BAHAMUT_UNAVAILABLE = "facebook_and_bahamut_unavailable"

# H1：per-server Nitter outage tag。
# `TAG_TWITTER_SOURCE_UNAVAILABLE` 是「全部 Nitter 失效」的聚合語意；
# 以下兩個則是「具體哪個 Nitter 帳號失效」的細粒度觀察訊號。partial outage
# 時（單一 server 失效、另一個正常）只寫 per-server tag，不升級為
# `server_health_fail`；全失效時可同時保留 `twitter_source_unavailable`
# 與兩個 per-server tag，dashboard / 警報可依需要選擇粒度。
TAG_NITTER_GL_SOURCE_UNAVAILABLE = "nitter_GL_source_unavailable"
TAG_NITTER_JP_SOURCE_UNAVAILABLE = "nitter_JP_source_unavailable"

# Per-server Nitter tag membership — H1 helper 透過這個對照表把
# collector 回傳的 server key list 翻成 tag list。新增 server（例如未來
# EN / KR）只需在這裡加常數 + 對照表項目，不必改 `main.py` 任何 inline
# 字串。
NITTER_PER_SERVER_TAG: dict[str, str] = {
    "GL": TAG_NITTER_GL_SOURCE_UNAVAILABLE,
    "JP": TAG_NITTER_JP_SOURCE_UNAVAILABLE,
}

# server-level health fail 認定為這兩個 tag 中的任一個；
# 僅在上游 + Bahamut fallback 同時失效時才升級。
# 注意：H1 per-server tag 故意不在此集合 — 單一 Nitter server outage
# 不得自動升級為 fatal，必須等 Bahamut fallback 也失效。
SERVER_HEALTH_FAIL_TAGS = frozenset({
    TAG_NITTER_AND_BAHAMUT_UNAVAILABLE,
    TAG_FACEBOOK_AND_BAHAMUT_UNAVAILABLE,
})

# 「server_health_fail」是出現在 human-readable `error` 欄位的純字面量標記，
# 由 P1-C 升級條件寫入。它不是 source_unavailable tag 本身（已在上面
# SERVER_HEALTH_FAIL_TAGS 處理），而是用來標示「本次 cycle 已升級至 server
# health fail 等級」。為了單一字串來源，集中在這裡暴露。
TAG_SERVER_HEALTH_FAIL = "server_health_fail"

# 來源名稱，用於 checkpoint 推進判定的輸出 (source_name)。
SOURCE_NAME_TWITTER = "twitter"
SOURCE_NAME_FACEBOOK = "facebook"
SOURCE_NAME_BAHAMUT = "bahamut"
# t_80117418: t_89f6418c 後續 — Wikiru / Fandom 兩條補充來源。
SOURCE_NAME_WIKIRU = "wikiru"
SOURCE_NAME_FANDOM = "fandom"
# t_e99d6284: Pocket Tactics GL 為 Bahamut 替代策略選定的
# attributable guide 來源，是 6th source。Wikiru / Fandom /
# Pocket Tactics 三條補充來源都走相同的「非 upstream+fallback
# pair」語意 — 失效不升級為 server_health_fail。
SOURCE_NAME_POCKETTACTICS = "pockettactics"


# ── source health / fallback 判定 ─────────────────────────────────────────────
def compute_source_unavailable_tags(
    twitter_ok: bool,
    facebook_ok: bool,
    bahamut_ok: bool,
    *,
    wikiru_ok: bool = True,
    fandom_ok: bool = True,
    pockettactics_ok: bool = True,
) -> list[str]:
    """
    輸入本輪來源成功狀態，輸出 P1-C 定義的
    `source_unavailable` tag 清單。

    順序緊跟 `main.py` 原本 `_update_checkpoints` 中的 inline 順序，
    以保證 `pipeline_runs.source_unavailable` 與 `error` 列在多個
    來源同時失效時的顯示順序不變：

        [twitter, facebook, bahamut, wikiru, fandom, pockettactics,
         nitter_and_bahamut, facebook_and_bahamut]

    設計原則（審計 F2 / D1）：

    * 單一來源失效 → 記錄 `*_source_unavailable`，但不升級為
      `server_health_fail`（只要其他 fallback 仍可用）。
    * 上游 + Bahamut fallback 同時失効 → 多記一個 server-level tag。

    t_80117418: 新增 Wikiru / Fandom 兩個 keyword-only 參數。兩個來源
    都是「補充來源」（非 upstream，亦非跨 server fallback），故其失效
    不會升級為 server-level health fail，只單獨記
    `wikiru_source_unavailable` / `fandom_source_unavailable`。預設
    值為 True（健康）以保留 P3-A 既有 3-arg 呼叫點的行為等價。

    t_e99d6284: 新增 Pocket Tactics keyword-only 參數。語意與
    Wikiru / Fandom 一致 — optional 補充來源，失效不升級 server-level
    health fail，只單獨記 `pockettactics_source_unavailable`。
    """
    tags: list[str] = []
    if not twitter_ok:
        tags.append(TAG_TWITTER_SOURCE_UNAVAILABLE)
    if not facebook_ok:
        tags.append(TAG_FACEBOOK_SOURCE_UNAVAILABLE)
    if not bahamut_ok:
        tags.append(TAG_BAHAMUT_SOURCE_UNAVAILABLE)
    # t_80117418: Wikiru / Fandom 補充來源失效，僅單獨記 tag，
    # 不參與 server_health_fail 升級條件（兩者非 upstream+fallback pair）。
    if not wikiru_ok:
        tags.append(TAG_WIKIRU_SOURCE_UNAVAILABLE)
    if not fandom_ok:
        tags.append(TAG_FANDOM_SOURCE_UNAVAILABLE)
    # t_e99d6284: Pocket Tactics 補充來源失效，同樣只單獨記 tag。
    if not pockettactics_ok:
        tags.append(TAG_POCKETTACTICS_SOURCE_UNAVAILABLE)
    if not twitter_ok and not bahamut_ok:
        tags.append(TAG_NITTER_AND_BAHAMUT_UNAVAILABLE)
    if not facebook_ok and not bahamut_ok:
        tags.append(TAG_FACEBOOK_AND_BAHAMUT_UNAVAILABLE)
    return tags


def compute_nitter_per_server_unavailable_tags(
    unavailable_servers: list[str] | tuple[str, ...] | None,
) -> list[str]:
    """
    把 ``TwitterCollector.fetch_recent_tweets`` 回傳的 per-server
    unavailable 訊號翻成 ``source_unavailable`` tag 清單（H1 修法）。

    輸入是 server key list（可能為 ``None`` / 空 list / 2-tuple /
    3-tuple 的 backward-compat seam 退化情形）。輸出保留輸入順序，
    不在 ``NITTER_PER_SERVER_TAG`` 對照表內的 server（例如未來新增
    但還沒補表項的）會被靜默略過，避免 main.py 必須隨新 server 同步
    修改字串。

    H1 合約：

    * 單一 server 失效，例如 ``["GL"]`` → ``["nitter_GL_source_unavailable"]``。
    * 全部 GL/JP 失效，例如 ``["GL", "JP"]`` →
      ``["nitter_GL_source_unavailable", "nitter_JP_source_unavailable"]``。
      全部失效時 caller 仍會另外 append
      ``TAG_TWITTER_SOURCE_UNAVAILABLE``（來自
      ``compute_source_unavailable_tags``），所以 caller 不必自行合併。
    * 空 list / ``None`` → 空 list，caller 直接跳過。
    """
    if not unavailable_servers:
        return []
    return [
        NITTER_PER_SERVER_TAG[server]
        for server in unavailable_servers
        if server in NITTER_PER_SERVER_TAG
    ]


def has_server_health_fail(source_unavailable_tags: list[str] | tuple[str, ...]) -> bool:
    """
    輸入 `source_unavailable` tag 清單，輸出是否主要來源與
    fallback 同時失効。

    P1-C：僅 `nitter_and_bahamut_unavailable` 與 `facebook_and_bahamut_unavailable`
    提升為 server-level 健康 fail；單一來源失効（例如
    `facebook_source_unavailable` 而 Bahamut 仍 OK）不計入。
    """
    return any(tag in SERVER_HEALTH_FAIL_TAGS for tag in source_unavailable_tags)


# ── pipeline status 判定 ──────────────────────────────────────────────────────
def should_pipeline_status_fail(
    server_health_fail: bool,
    llm_should_alarm: bool,
    llm_extraction_failed: bool,
) -> bool:
    """
    輸出本 `pipeline_runs` 個 `status` 是否應記為 `failed`。

    三個升級為 fatal 的條件（結合 audit F2 + P1-C + P1-A）：

    * `server_health_fail`    — 上游 + Bahamut fallback 同時失効。
    * `llm_should_alarm`      — P1-A：連續三個週期全 LLM post 失効。
    * `llm_extraction_failed` — F2 合約：任一 LLM batch 沒有成功。

    單一 `source_unavailable`（例如 `facebook_source_unavailable` 而
    Bahamut OK）不是 fatal；pipeline 狀態仍為 `done`。
    """
    return bool(server_health_fail or llm_should_alarm or llm_extraction_failed)


# ── checkpoint update policy ──────────────────────────────────────────────────
# (source_name, update, should_save) tuple 類型，識別是並包含在
# `list` 中以統一輸出順序。caller 跟隨順序做 save/log。
# `update` 在 helper 中保持類型柔性 (不限訂 dict 子型)，
# caller 會在推新時強換成其獨有的 checkpoint 結構。
CheckpointDecision = tuple[str, Optional[Any], bool]


def decide_checkpoint_actions(
    twitter_ok: bool,
    facebook_ok: bool,
    bahamut_ok: bool,
    twitter_update: Any,
    facebook_update: Any,
    bahamut_update: Any,
    *,
    wikiru_ok: bool = True,
    fandom_ok: bool = True,
    wikiru_update: Any = None,
    fandom_update: Any = None,
    pockettactics_ok: bool = True,
    pockettactics_update: Any = None,
) -> list[CheckpointDecision]:
    """
    來源獨立 checkpoint 推進判定（P1-C）。

    以 `CodeBot._update_checkpoints` 原本的順序輸出（t_80117418 後
    擴展為 5 條，t_e99d6284 後擴展為 6 條）：

    ``[(twitter, twitter_update, should_save),
       (facebook, facebook_update, should_save),
       (bahamut, bahamut_update, should_save),
       (wikiru,  wikiru_update,  should_save),
       (fandom,  fandom_update,  should_save),
       (pockettactics, pockettactics_update, should_save)]``

    來源 `should_save = True` 的條件（audit F2 / D1 合約）：

    * 該來源本輪 `*_ok = True`（上游未失効），以及
    * 該來源返了一個 non-None `update`（零增量不推進，這是
      「零差量」的自然跳選）。

    並不代替 `CodeBot._save_*_checkpoint` 中的 DB I/O。caller 仍需貫跟並
    讀取 `update`、執行 `db.upsert_checkpoint(...)`，以及記錄 INFO/WARNING
    日誌。

    t_80117418: 新增 Wikiru / Fandom 兩個 keyword-only 參數，與 P3-A
    既有 3-arg 呼叫點完全等價（wikiru_ok=True, fandom_ok=True,
    wikiru_update=None, fandom_update=None → 既有 call site 仍
    只看前 3 個 tuple 的索引）。main.py 在 Wikiru / Fandom 接好後，
    將會傳入實際的 bool 與 update；5 個 tuple 的順序固定，方便 caller
    用 SOURCE_NAME_* 對照走查。

    t_e99d6284: 新增 Pocket Tactics keyword-only 參數。語意與
    Wikiru / Fandom 一致 — 補充來源，獨立推進 checkpoint。
    """
    # 來源 `should_save` 條件：`*_ok and *_update is not None`。
    # 刻意不用 payload truthiness（`bool(*_ok and *_update)`），因為
    # 原 `CodeBot._update_checkpoints` 的契約是「推進 checkpoint」由
    # `update is not None` 觸發；falsy-but-non-None 的 update（如 `{}`、
    # `""`、`0`）仍代表來源有回應且 caller 已收到 payload，應照原
    # 行為推進並寫入 DB。改用 truthiness 會把這些 payload 當作
    # 「零差量」跳過，破壞 F2 / D1 的等價 refactor 要求。
    return [
        (
            SOURCE_NAME_TWITTER,
            twitter_update,
            bool(twitter_ok and twitter_update is not None),
        ),
        (
            SOURCE_NAME_FACEBOOK,
            facebook_update,
            bool(facebook_ok and facebook_update is not None),
        ),
        (
            SOURCE_NAME_BAHAMUT,
            bahamut_update,
            bool(bahamut_ok and bahamut_update is not None),
        ),
        # t_80117418: Wikiru JP / Fandom GL 兩條補充來源的 checkpoint
        # 推進。判定條件與其他來源完全一致 — 來源 OK 且 update 非 None。
        (
            SOURCE_NAME_WIKIRU,
            wikiru_update,
            bool(wikiru_ok and wikiru_update is not None),
        ),
        (
            SOURCE_NAME_FANDOM,
            fandom_update,
            bool(fandom_ok and fandom_update is not None),
        ),
        # t_e99d6284: Pocket Tactics GL 6th source — 同樣的獨立
        # 推進判定。
        (
            SOURCE_NAME_POCKETTACTICS,
            pockettactics_update,
            bool(pockettactics_ok and pockettactics_update is not None),
        ),
    ]
