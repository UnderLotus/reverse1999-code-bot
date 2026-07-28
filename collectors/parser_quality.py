"""
R1999 Code Bot v2 — Parser-primary completeness guard.

t_22a7356d (Phase 3 / W3): Wikiru JP / Fandom GL 的 deterministic parser
是 Step 5 / resume Layer 2 的 primary extractor。Before this task the
main.py short-circuit was ``if rows: mark_parser_handled + continue`` —
``rows non-empty`` was the only completeness gate. 這在以下 audit 情境
會 silent 走 fast path 而不觸發 LLM fallback：

  * **Code-section hash 變動但 rows 明顯減少**：collector emit gate
    看到 canonical payload sha 改了（代表 wiki 編輯改動了 code 區
    段），但 parser 拿到的 row 數比上一次 emit 顯著少 — typical
    wiki-class 結構變動，把 code 表格的 reward 欄位換成可折疊
    section，導致 parser 用 anchor 找到第一個 table，但每個 row 的
    code cell 解析失敗只剩 1-2 個 lucky rows。Audit 應該走 LLM
    fallback 而不是 silent 處理掉。
  * **Parser 找到表格但 active rows 為 0**：wikiru 沒有 active /
    expired 區分，anchor-matched table 沒有任何 code-shaped first
    cell，整個 table 被 parser 跳過。Collector 仍把它視為完整
    payload。會 silent 跳過一個實際上可能含 code 的 emit。
  * **Parser row count 與 collector hint 不一致**：collector 在
    ``_wikiru_parser_rows`` hint 標了 N，但 parser 這次只回 M（M
    ≪ N）— 代表 parser anchor / cell-shape classifier 漂移。
    parser-only 不該視為 complete。
  * **Fandom active / expired counts 不合理**：collector 標
    ``_fandom_active_rows=3 _fandom_expired_rows=3``，parser
    卻只回 1 個 row 或 active/expired 比例反轉 — hint 跟
    parser 結果分歧時代表其中一個 stale 了，應該走 LLM fallback
    而不是 mark_parser_handled。

Design
------
The guard is a small function that consumes:

  * ``platform`` — ``"wikiru_jp"`` or ``"fandom_gl"``;
  * ``rows`` — the deterministic-parser output list;
  * ``collector_hint`` — the synthetic-post dict from the collector
    carrying ``_wikiru_parser_rows`` / ``_fandom_active_rows`` /
    ``_fandom_expired_rows`` when available (``None`` keys when the
    post didn't carry them, e.g. on resume re-fetched paths);
  * the ``source_url`` for log lines.

It returns a ``ParserQualityResult`` namedtuple with three fields:

  * ``complete: bool`` — True iff the parser output is trustworthy
    enough to short-circuit LLM;
  * ``reason: str`` — a short identifier (``"row_count_mismatch"`` /
    ``"all_expired_legitimate"`` / ``"wikiru_table_empty_row"`` /
    ``"complete"`` / ...) that downstream logs / metrics / tests can
    pin against;
  * ``detail: str`` — a human-readable explanation, used in the
    ``logger.warning`` call when ``complete=False``.

The guard NEVER raises — it is a diagnostic layer, and a crash here
would corrupt the cycle.  All comparisons are int-bounded so a None
hint simply degrades to ``complete=True`` (the legacy behaviour the
existing tests rely on for resume re-fetched posts).

Contract
--------
1. ``rows == []`` → NOT ``complete``: parser 沒解出東西，caller
   應 fallback LLM。Reason ``"empty"``。

2. ``rows`` non-empty AND no hint fields → ``complete=True``
   (resume path / legacy post shape). Reason ``"no_hint"``.

3. Wikiru: ``rows`` 非空但 ``row_count != _wikiru_parser_rows``
   → ``complete=False``, reason ``"wikiru_row_count_mismatch"``。
   ``_wikiru_parser_rows`` 未設置時視同 no hint。

4. Wikiru: rows 非空且數量一致 → ``complete=True``。

5. Fandom:
   * ``active + expired`` 從 parser 重算（active = rows without
     status=='expired', expired = status=='expired'）。
   * 若 ``_fandom_active_rows`` 與 ``_fandom_expired_rows`` 都有：
     - active / expired 都 0 但 hint 非 0 → ``complete=False``，
       reason ``"fandom_empty_against_hint"``。
     - active 計算值 ≠ hint → ``complete=False``，
       reason ``"fandom_active_count_mismatch"``。
     - expired 計算值 ≠ hint → ``complete=False``，
       reason ``"fandom_expired_count_mismatch"``。
   * active==0 且 expired>0 但 hint 全 0（hint 不存在）→ 視為
     合法 「all expired」 completion（已有 TestFandomExpiredOnly
     守），reason ``"fandom_all_expired_legitimate"``，
     ``complete=True``。
   * active>0（含 hint 不一致但 active>0 仍標 complete=False
     一律 fallback LLM）。
"""

from __future__ import annotations

import logging
from typing import NamedTuple, Optional

logger = logging.getLogger(__name__)


# Stable string identifiers so the audit / log dashboards can pin
# against enum-like values without scraping free-form text.
REASON_COMPLETE = "complete"
REASON_NO_HINT = "no_hint"
REASON_EMPTY = "empty"
REASON_WIKIRU_ROW_COUNT_MISMATCH = "wikiru_row_count_mismatch"
REASON_FANDOM_EMPTY_AGAINST_HINT = "fandom_empty_against_hint"
REASON_FANDOM_ACTIVE_COUNT_MISMATCH = "fandom_active_count_mismatch"
REASON_FANDOM_EXPIRED_COUNT_MISMATCH = "fandom_expired_count_mismatch"
REASON_FANDOM_ALL_EXPIRED_LEGITIMATE = "fandom_all_expired_legitimate"
REASON_POCKETTACTICS_ROW_COUNT_MISMATCH = "pockettactics_row_count_mismatch"


class ParserQualityResult(NamedTuple):
    complete: bool
    reason: str
    detail: str


def _split_fandom_status(rows: list[dict]) -> tuple[int, int]:
    """Return ``(active, expired)`` parsed from Fandom parser rows.

    Rows whose ``status`` is ``"expired"`` are counted as expired; all
    others (including missing status) are counted as active. This
    mirrors ``collectors.fandom_collector``'s publishable-row counting
    so the guard sees the same numbers the pipeline will use.
    """
    expired = sum(1 for r in rows if (r.get("status") or "active") == "expired")
    active = len(rows) - expired
    return active, expired


def assess_parser_completeness(
    *,
    platform: str,
    rows: list[dict],
    collector_hint: Optional[dict] = None,
    source_url: str = "",
) -> ParserQualityResult:
    """Decide whether the parser output is complete enough to bypass LLM.

    Args:
        platform: ``"wikiru_jp"`` or ``"fandom_gl"``. Any other value
            (e.g. Twitter / Bahamut) returns ``complete=True`` with
            reason ``"complete"`` so the caller falls back to the
            existing LLM-only behaviour for non-Wikiru/Fandom platforms.
        rows: Output of the deterministic parser; ``[]`` is fine and
            means "parser empty, fall back to LLM".
        collector_hint: Optional ``post`` dict carrying the collector's
            parser-row-count hints (``_wikiru_parser_rows``,
            ``_fandom_active_rows``, ``_fandom_expired_rows``). When
            omitted / all keys are absent, the guard degrades to
            ``complete=True`` if ``rows`` is non-empty (the resume
            path / legacy post shape). Resume re-fetched posts do NOT
            carry these hints; the audit explicitly accepts that the
            short-circuit still fires on the existing `if rows:` path.
        source_url: Used purely for the warning log line so an operator
            chasing a divergence can correlate it back to the post.

    Returns:
        ``ParserQualityResult(complete, reason, detail)``. Never raises.
    """
    # 1. Empty rows → always fallback, but the REASON depends on
    #    whether a hint predicted non-zero rows (= divergence; log
    #    noisily) or the page is legitimately empty (= quiet empty
    #    fallback).
    if not rows:
        if platform == "wikiru_jp":
            hint = collector_hint or {}
            hint_count = hint.get("_wikiru_parser_rows")
            try:
                hint_count_i = int(hint_count) if hint_count is not None else None
            except (TypeError, ValueError):
                hint_count_i = None
            if hint_count_i is not None and hint_count_i > 0:
                detail = (
                    f"Wikiru parser returned 0 rows but collector "
                    f"hint said {hint_count_i} (canonical code payload "
                    f"diverge — wiki structure likely drifted); source_url="
                    f"{source_url!r}"
                )
                logger.warning(
                    "t_22a7356d W3 completeness guard fired: %s; "
                    "falling back to LLM (no mark_parser_handled).",
                    detail,
                )
                return ParserQualityResult(
                    complete=False,
                    reason=REASON_WIKIRU_ROW_COUNT_MISMATCH,
                    detail=detail,
                )
        elif platform == "fandom_gl":
            hint = collector_hint or {}
            try:
                active_i = (
                    int(hint["_fandom_active_rows"])
                    if hint.get("_fandom_active_rows") is not None else None
                )
            except (TypeError, ValueError):
                active_i = None
            try:
                expired_i = (
                    int(hint["_fandom_expired_rows"])
                    if hint.get("_fandom_expired_rows") is not None else None
                )
            except (TypeError, ValueError):
                expired_i = None
            if (
                (active_i is not None and active_i > 0)
                or (expired_i is not None and expired_i > 0)
            ):
                detail = (
                    f"Fandom parser returned 0 rows but hint says active="
                    f"{active_i!r} expired={expired_i!r}; "
                    f"source_url={source_url!r}"
                )
                logger.warning(
                    "t_22a7356d W3 completeness guard fired: %s; "
                    "falling back to LLM (no mark_parser_handled).",
                    detail,
                )
                return ParserQualityResult(
                    complete=False,
                    reason=REASON_FANDOM_EMPTY_AGAINST_HINT,
                    detail=detail,
                )
        elif platform == "pockettactics_gl":
            # t_a212d9d6 Fix #5: Pocket Tactics hint divergence.
            # The collector's ``_pockettactics_parser_rows`` hint
            # reports the number of active rows the collector's
            # parser produced. If the main.py re-parse returns 0
            # rows against a non-zero hint, the post body in
            # ``collector_hint`` has drifted from the live page
            # (the previous shape emitted plain-text which the
            # parser could not re-parse — that regression is now
            # fixed by emitting the original HTML). Either way,
            # refuse to mark parser-handled and fall back to LLM
            # so a missing row doesn't silently bypass extraction.
            hint = collector_hint or {}
            try:
                hint_count_i = (
                    int(hint["_pockettactics_parser_rows"])
                    if hint.get("_pockettactics_parser_rows") is not None
                    else None
                )
            except (TypeError, ValueError):
                hint_count_i = None
            if hint_count_i is not None and hint_count_i > 0:
                detail = (
                    f"Pocket Tactics parser returned 0 rows but "
                    f"collector hint said {hint_count_i}; source_url="
                    f"{source_url!r}"
                )
                logger.warning(
                    "t_a212d9d6 completeness guard fired: %s; "
                    "falling back to LLM (no mark_parser_handled).",
                    detail,
                )
                return ParserQualityResult(
                    complete=False,
                    reason=REASON_POCKETTACTICS_ROW_COUNT_MISMATCH,
                    detail=detail,
                )
        return ParserQualityResult(
            complete=False,
            reason=REASON_EMPTY,
            detail=f"parser returned 0 rows for platform={platform!r}",
        )

    # 2. Non-Wikiru / non-Fandom platform: nothing to assert — keep
    #    the legacy "non-empty rows ⇒ short-circuit" behaviour for
    #    any future parser-added platform.
    if platform not in ("wikiru_jp", "fandom_gl", "pockettactics_gl"):
        return ParserQualityResult(
            complete=True,
            reason=REASON_COMPLETE,
            detail=f"platform={platform!r} — no completeness guard wired",
        )

    hint = collector_hint or {}

    if platform == "wikiru_jp":
        hint_count = hint.get("_wikiru_parser_rows")
        if hint_count is None:
            # Resume / legacy / no-hint path: do not gate.
            return ParserQualityResult(
                complete=True,
                reason=REASON_NO_HINT,
                detail="no _wikiru_parser_rows hint; legacy short-circuit",
            )
        try:
            hint_count_int = int(hint_count)
        except (TypeError, ValueError):
            return ParserQualityResult(
                complete=True,
                reason=REASON_NO_HINT,
                detail=(
                    f"unparseable _wikiru_parser_rows hint "
                    f"{hint_count!r}; legacy short-circuit"
                ),
            )
        if len(rows) != hint_count_int:
            detail = (
                f"Wikiru parser returned {len(rows)} rows but collector "
                f"hint said {hint_count_int} (canonical code payload "
                f"diverge — wiki structure likely drifted); source_url="
                f"{source_url!r}"
            )
            logger.warning(
                "t_22a7356d W3 completeness guard fired: %s; "
                "falling back to LLM (no mark_parser_handled).",
                detail,
            )
            return ParserQualityResult(
                complete=False,
                reason=REASON_WIKIRU_ROW_COUNT_MISMATCH,
                detail=detail,
            )
        return ParserQualityResult(
            complete=True,
            reason=REASON_COMPLETE,
            detail=(
                f"Wikiru parser rows match hint ({hint_count_int}); "
                "fast path"
            ),
        )

    # platform == "pockettactics_gl" (t_a212d9d6 Fix #5)
    if platform == "pockettactics_gl":
        pt_hint_count = hint.get("_pockettactics_parser_rows")
        if pt_hint_count is None:
            # Resume / legacy / no-hint path: do not gate.
            return ParserQualityResult(
                complete=True,
                reason=REASON_NO_HINT,
                detail=(
                    "no _pockettactics_parser_rows hint; legacy "
                    "short-circuit"
                ),
            )
        try:
            pt_hint_int = int(pt_hint_count)
        except (TypeError, ValueError):
            return ParserQualityResult(
                complete=True,
                reason=REASON_NO_HINT,
                detail=(
                    f"unparseable _pockettactics_parser_rows hint "
                    f"{pt_hint_count!r}; legacy short-circuit"
                ),
            )
        if len(rows) != pt_hint_int:
            detail = (
                f"Pocket Tactics parser returned {len(rows)} rows but "
                f"collector hint said {pt_hint_int}; source_url="
                f"{source_url!r}"
            )
            logger.warning(
                "t_a212d9d6 completeness guard fired: %s; "
                "falling back to LLM (no mark_parser_handled).",
                detail,
            )
            return ParserQualityResult(
                complete=False,
                reason=REASON_POCKETTACTICS_ROW_COUNT_MISMATCH,
                detail=detail,
            )
        return ParserQualityResult(
            complete=True,
            reason=REASON_COMPLETE,
            detail=(
                f"Pocket Tactics parser rows match hint ({pt_hint_int}); "
                "fast path"
            ),
        )

    # platform == "fandom_gl"
    if platform != "fandom_gl":
        # Defensive: should be unreachable because the early-return
        # above blocks unknown platforms.
        return ParserQualityResult(
            complete=True,
            reason=REASON_COMPLETE,
            detail=(
                f"platform={platform!r} — reached tail branch, no "
                "completeness guard wired"
            ),
        )
    active_hint = hint.get("_fandom_active_rows")
    expired_hint = hint.get("_fandom_expired_rows")
    parsed_active, parsed_expired = _split_fandom_status(rows)

    if active_hint is None and expired_hint is None:
        # No Fandom hints — resume path or legacy. The legacy
        # ``if rows:`` short-circuit was already considered complete
        # for this case in the resume tests (see e.g.
        # ``TestWikiruResumeParserPrimary`` / ``TestFandomResumeParserPrimary``).
        return ParserQualityResult(
            complete=True,
            reason=REASON_NO_HINT,
            detail="no fandom hint fields; legacy short-circuit",
        )

    # At least one Fandom hint present → apply the count check.
    def _coerce(v):
        try:
            return None if v is None else int(v)
        except (TypeError, ValueError):
            return None

    active_hint_i = _coerce(active_hint)
    expired_hint_i = _coerce(expired_hint)

    # All-expired legitimate case: parser 算出 active=0 expired>0，
    # hint 是 0/0 視作合法。已有 TestFandomExpiredOnlyParserHandled。
    if (
        parsed_active == 0
        and parsed_expired > 0
        and (active_hint_i in (None, 0))
        and (expired_hint_i in (None, 0))
    ):
        return ParserQualityResult(
            complete=True,
            reason=REASON_FANDOM_ALL_EXPIRED_LEGITIMATE,
            detail=(
                f"Fandom parser all-expired (active=0 expired="
                f"{parsed_expired}); hint says hint is absent or zero; "
                "mark_parser_handled is correct (no extractions to ship)."
            ),
        )

    # Hint 報有 row 但 parser 完全沒 row → divergence.
    if (
        parsed_active == 0
        and parsed_expired == 0
        and (
            (active_hint_i is not None and active_hint_i > 0)
            or (expired_hint_i is not None and expired_hint_i > 0)
        )
    ):
        detail = (
            f"Fandom parser returned 0 rows but hint says active="
            f"{active_hint_i!r} expired={expired_hint_i!r}; "
            f"source_url={source_url!r}"
        )
        logger.warning(
            "t_22a7356d W3 completeness guard fired: %s; "
            "falling back to LLM (no mark_parser_handled).",
            detail,
        )
        return ParserQualityResult(
            complete=False,
            reason=REASON_FANDOM_EMPTY_AGAINST_HINT,
            detail=detail,
        )

    # active count mismatch.
    if active_hint_i is not None and parsed_active != active_hint_i:
        detail = (
            f"Fandom parser active={parsed_active} rows but hint "
            f"says _fandom_active_rows={active_hint_i}; source_url="
            f"{source_url!r}"
        )
        logger.warning(
            "t_22a7356d W3 completeness guard fired: %s; "
            "falling back to LLM (no mark_parser_handled).",
            detail,
        )
        return ParserQualityResult(
            complete=False,
            reason=REASON_FANDOM_ACTIVE_COUNT_MISMATCH,
            detail=detail,
        )

    # expired count mismatch.
    if expired_hint_i is not None and parsed_expired != expired_hint_i:
        detail = (
            f"Fandom parser expired={parsed_expired} rows but hint "
            f"says _fandom_expired_rows={expired_hint_i}; source_url="
            f"{source_url!r}"
        )
        logger.warning(
            "t_22a7356d W3 completeness guard fired: %s; "
            "falling back to LLM (no mark_parser_handled).",
            detail,
        )
        return ParserQualityResult(
            complete=False,
            reason=REASON_FANDOM_EXPIRED_COUNT_MISMATCH,
            detail=detail,
        )

    return ParserQualityResult(
        complete=True,
        reason=REASON_COMPLETE,
        detail=(
            f"Fandom parser rows match hint (active={parsed_active} "
            f"expired={parsed_expired}); fast path"
        ),
    )


__all__ = [
    "ParserQualityResult",
    "assess_parser_completeness",
    "REASON_COMPLETE",
    "REASON_NO_HINT",
    "REASON_EMPTY",
    "REASON_WIKIRU_ROW_COUNT_MISMATCH",
    "REASON_FANDOM_EMPTY_AGAINST_HINT",
    "REASON_FANDOM_ACTIVE_COUNT_MISMATCH",
    "REASON_FANDOM_EXPIRED_COUNT_MISMATCH",
    "REASON_FANDOM_ALL_EXPIRED_LEGITIMATE",
    "REASON_POCKETTACTICS_ROW_COUNT_MISMATCH",
]
