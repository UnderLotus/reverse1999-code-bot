"""
R1999 Code Bot v2 — Main entry point and orchestration loop.

Cycle flow (every CYCLE_INTERVAL_HOURS hours):
  Collect → Coarse filter → Accumulate → LLM fine filter → DB write → Publish new
"""

import logging
import sqlite3
import time

import schedule

import config
from collectors.twitter_collector import TwitterCollector
from collectors.bahamut_collector import BahamutCollector
from collectors.facebook_collector import FacebookCollector
# t_80117418: t_89f6418c 後續 — 兩條「補充來源」的 collector 接入。
# Wikiru JP 與 Fandom GL 兩條 wiki / promo page 來源為主流程的
# 補充資料源，與 Nitter / Facebook / Bahamut 並列為 CodeBot 5 條
# source 之一（main_policy SOURCE_NAME_*）。失敗時僅單獨記
# `wikiru_source_unavailable` / `fandom_source_unavailable`，不
# 升級為 server-level health fail（兩者非 upstream+fallback pair）。
from collectors.wikiru_collector import WikiruCollector
from collectors.fandom_collector import FandomCollector
# t_e99d6284: Pocket Tactics GL 是 Bahamut 替代策略選定的 attributable
# guide 來源。與既有 5 條 collector 並列，由 ``_collect_pockettactics``
# wrapper 接入 run_cycle。失敗時僅單獨記
# `pockettactics_source_unavailable`，不升級 server-level health fail。
from collectors.pockettactics_collector import PocketTacticsCollector
# t_e99d6284: Facebook TW post 的 deterministic 解析器（補給福利 /
# 兌換截止期限 anchor）。原本只有 LLM-fallback 一條路，現在官方 Facebook
# 走 parser-primary 路徑：anchor 完整 → 直接 emit，缺 expiry →
# 標 llm_required → 仍走 LLM 一條 round-trip 補完。
from collectors.facebook_parser import parse_facebook_post, to_extraction_results as facebook_to_extraction_results
# t_e99d6284: Pocket Tactics 對應的 deterministic 解析器（活躍列表 +
# article:modified_time freshness evidence）。
from collectors import pockettactics_parser
# t_e99d6284: same-cycle reconciliation layer. 在 DB 寫入前，把
# ``(code, server)`` bucket 內多源觀察合併成單一 canonical row，
# 權威來源優先（official > public wiki > attributable guide >
# bahamut），tie-break 用 field quality。Fix the UP9VYKDG regression
# where a Bahamut 7/13 row silently beat the official 2026/7/19 row.
from collectors.reconcile_same_cycle import (
    normalize_code,
    normalize_server,
    reconcile_same_cycle_observations,
)
from collectors.source_authority import (
    OFFICIAL,
    PUBLIC_WIKI,
    ATTRIBUTABLE_GUIDE,
    BAHAMUT,
    authority_for_platform,
)
# t_80117418: 兩條補充來源的 deterministic parser — primary 抽取
# 路徑。wikiru_jp / fandom_gl 平台先走 parser，0 row 才丟 LLM
# fallback（Fandom 過期碼用 `include_expired=False` 在 extraction
# boundary 過濾掉，不進 extracted_codes / publish queue）。
from collectors import wikiru_parser, fandom_parser
from collectors.parser_quality import assess_parser_completeness
from filters.coarse_filter import coarse_filter
from llm.fine_filter import LLMFineFilter
from publisher.formatter import (
    _count_graphemes,
    _is_likely_redeem_code,
    format_bluesky_post,
    format_composite_post,
    format_cross_server_composite_post,
    health_check_formatter,
    split_into_composite_batches,
)
from publisher.bluesky_bot import BlueskyPublisher
from storage import db
from startup_identity import emit_startup_identity_once

# P3-A: 輕量 policy helper 拆分。See main_policy.py docstring + audit D3.
# 只用於 source health / fallback 判定、checkpoint update policy、
# pipeline status 判定；不介入 LLM retry / resume / DB I/O。
from main_policy import (
    SOURCE_NAME_BAHAMUT,
    SOURCE_NAME_FACEBOOK,
    SOURCE_NAME_FANDOM,
    SOURCE_NAME_POCKETTACTICS,
    SOURCE_NAME_TWITTER,
    SOURCE_NAME_WIKIRU,
    TAG_SERVER_HEALTH_FAIL,
    compute_nitter_per_server_unavailable_tags,
    compute_source_unavailable_tags,
    decide_checkpoint_actions,
    has_server_health_fail,
    should_pipeline_status_fail,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger("main")


def _format_llm_batch_failure_error(
    current_error_msg: str | None,
    failures: list[dict],
    attempted: int,
    *,
    prefix: str,
    logger: logging.Logger,
    metrics: dict,
    source: str,
) -> str:
    """
    Build a deterministic error string and update the cycle metrics for an
    LLM batch-failure scenario (t_f8b16b11 F2). Returns the (possibly
    extended) error message.

    The string format is stable so the ``pipeline_runs.error`` column is
    useful in dashboards: ``"<prefix>:<failed>/<attempted> batches;
    primary=...; fallback=...; first_batch_post_ids=[...]"``.

    The function does NOT mutate ``metrics["llm_batches_*"]`` in place
    beyond the additive pattern that the caller already uses; we keep the
    helper side-effect-free on the caller's ``metrics`` dict to avoid
    double-counting if the caller has already updated it.
    """
    if not failures:
        return current_error_msg or ""
    sample = failures[0]
    err_str = (
        f"{prefix}:{len(failures)}/{attempted} batches; "
        f"primary={sample.get('primary_error')!s}; "
        f"fallback={sample.get('fallback_error')!s}; "
        f"first_batch_post_ids={sample.get('post_ids')}"
    )
    if current_error_msg is None:
        new_err = err_str
    else:
        new_err = f"{current_error_msg}; {err_str}"
    metrics["llm_batches_failed"] = (
        metrics.get("llm_batches_failed", 0) + len(failures)
    )
    metrics["llm_batches_attempted"] = (
        metrics.get("llm_batches_attempted", 0) + attempted
    )
    logger.error(
        "%s LLM batch failures: %d/%d batches lost; "
        "cycle will fail-closed. First failure: %s",
        source, len(failures), attempted, err_str,
    )
    return new_err


def _update_llm_fail_streak(attempted: int, succeeded: int) -> tuple[int, bool]:
    """
    P1-A: track consecutive cycles where the LLM step had candidates but
    produced zero successes (audit F1: "連續三週期全部 LLM post 失敗時觸發
    health fail / alarm 記錄").

    The streak lives in ``app_settings`` so it survives container restarts.
    A single LLM success resets it; a no-LLM-work cycle leaves it alone
    (so a recovery cycle that happens to have no candidates doesn't wipe
    a real alarm pattern).

    Returns ``(new_streak, should_alarm)``. The alarm is one-shot: once it
    fires, ``llm_fail_alarm_v1`` is set, and subsequent all-fail cycles
    keep the streak counter growing but do NOT re-fire. A single
    successful cycle clears the alarm so the next breach can re-fire.
    """
    threshold = int(getattr(config, "LLM_FAIL_ALARM_THRESHOLD", 3))
    try:
        raw_current = db.get_setting("llm_fail_streak", "0") or "0"
        current = int(raw_current)
    except (TypeError, ValueError):
        current = 0
    if attempted <= 0:
        return current, False
    if succeeded > 0:
        db.set_setting("llm_fail_streak", "0")
        db.set_setting("llm_fail_alarm_v1", "0")
        return 0, False
    new_streak = current + 1
    db.set_setting("llm_fail_streak", str(new_streak))
    if new_streak < threshold:
        return new_streak, False
    already_armed = db.get_setting("llm_fail_alarm_v1", "0") == "1"
    if already_armed:
        return new_streak, False
    db.set_setting("llm_fail_alarm_v1", "1")
    return new_streak, True


def _log_publishable_queue_breakdown(
    unpublished: list[dict],
    logger: logging.Logger,
) -> None:
    """
    t_f8b16b11 F1 — observability helper.

    When ``get_unpublished_codes()`` returns empty, the operator should
    still see *why* there is nothing to publish. This function breaks the
    universe of ``extracted_codes`` rows into:
      * ``expired``     — marked expired (published=-1), or an unmarked
        published=0 row whose parsed expiry has passed
      * ``dedup_suppressed`` — same code exists on a higher-priority server
      * ``publishable``  — would have been returned by get_unpublished_codes()
      * ``total``        — every row in the table regardless of state

    Logs the breakdown at INFO level. Failures are caught and logged at
    WARNING — the helper must never raise into the cycle.
    """
    try:
        conn = db.get_connection()
        # Window the rows to recent ones so the diagnostic stays cheap on
        # long-running installs. The bot only acts on the not-yet-published
        # set; everything older than 30 days is irrelevant for the "why is
        # the queue empty" question.
        from datetime import datetime, timezone, timedelta

        cutoff = (
            datetime.now(timezone.utc).replace(tzinfo=None)
            - timedelta(days=30)
        ).isoformat()
        # t_2b0f061a: also pull publish_state so the breakdown can show
        # how many rows are baseline_suppressed (cold-start gate) — the
        # operator needs to see this when the publishable count is zero
        # and the suppression count is non-zero, so they can confirm
        # the cold-start gate is doing its job.
        rows = conn.execute(
            """
            SELECT id, code, server, published, expiry_parsed, publish_state
            FROM extracted_codes
            WHERE extracted_at >= ?
            """,
            (cutoff,),
        ).fetchall()
        conn.close()

        total = len(rows)
        # SQLite's CURRENT_TIMESTAMP is UTC (no tz suffix), so plain string
        # compare works for ISO-8601 timestamps stored by insert_extracted_code.
        now_iso = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        expired = sum(
            1 for r in rows
            if r["published"] == -1
            or (
                r["published"] == 0
                and r["expiry_parsed"]
                and str(r["expiry_parsed"]) < now_iso
            )
        )
        # t_2b0f061a: baseline_suppressed count — rows tagged
        # publish_state='baseline_suppressed' that are still published=0.
        # Expected to be non-zero only right after a fresh DB / checkpoint
        # wipe; in steady state this should be 0.
        suppressed = sum(
            1 for r in rows
            if r["published"] == 0
            and r["publish_state"]
            and str(r["publish_state"]) != "new"
        )
        # Dedup suppression: a row is suppressed if there is another row
        # for the same code on a strictly-higher-priority server.
        _SERVER_RANK = {"JP": 3, "GL": 2, "EN": 2, "TW": 1}
        codes_by_str: dict[str, list[str]] = {}
        for r in rows:
            codes_by_str.setdefault(r["code"], []).append((r["server"] or "").upper())
        suppressed_codes: set[int] = set()
        for code, servers in codes_by_str.items():
            if len(servers) < 2:
                continue
            max_rank = max(_SERVER_RANK.get(s, 0) for s in servers)
            for r in rows:
                if r["code"] != code:
                    continue
                if r["published"] == 0 and _SERVER_RANK.get((r["server"] or "").upper(), 0) < max_rank:
                    suppressed_codes.add(r["id"])
        dedup_suppressed = len(suppressed_codes)
        publishable = len(unpublished)
        already_published = sum(1 for r in rows if r["published"] == 1)
        logger.info(
            "No unpublished codes to publish. "
            "Queue breakdown (last 30d): publishable=%d, expired=%d, "
            "suppressed=%d, dedup_suppressed=%d, already_published=%d, total=%d",
            publishable, expired, suppressed, dedup_suppressed, already_published, total,
        )
    except Exception as exc:  # noqa: BLE001 — observability must never break the cycle
        logger.warning("Queue breakdown logging failed: %s", exc)


def _summarize_bahamut_checkpoint(update: dict) -> str:
    """Return a bounded Bahamut checkpoint summary for production logs.

    The complete checkpoint, including the cumulative baseline envelope, is
    still persisted to SQLite. Logging every row duplicates that durable state
    and grows without bound, so the log surface is restricted to operational
    identity and counts.
    """
    semantic_sha = str(
        update.get("last_seen_code_payload_sha256") or "unknown"
    )[:12]
    baseline = update.get("baseline_identity")
    raw_rows = baseline.get("rows", []) if isinstance(baseline, dict) else []
    rows = raw_rows if isinstance(raw_rows, list) else []
    counts = {"TW": 0, "JP": 0, "GL": 0}
    for row in rows:
        if not isinstance(row, dict):
            continue
        server = str(row.get("server") or "").upper()
        if server in counts:
            counts[server] += 1

    server_dates = update.get("server_update_dates")
    date_parts = []
    if isinstance(server_dates, dict):
        for server in ("TW", "JP", "GL"):
            value = str(server_dates.get(server) or "unknown")[:16]
            date_parts.append(f"{server}:{value}")

    dates_summary = ",".join(date_parts) if date_parts else "unknown"
    fetched_at = str(update.get("fetched_at") or "unknown")[:40]
    http_status = str(update.get("http_status") or "unknown")[:12]
    return (
        f"semantic_sha={semantic_sha} baseline_rows={len(rows)} "
        f"(TW={counts['TW']} JP={counts['JP']} GL={counts['GL']}) "
        f"server_dates={dates_summary} http_status={http_status} "
        f"fetched_at={fetched_at}"
    )


def _build_publish_payloads(
    unpublished: list[dict],
    min_batch_size: int = 2,
) -> tuple[
    list[tuple[list[int], str]],
    list[tuple[int, str]],
    list[dict],
]:
    """
    Group unpublished codes into (composite_batches, singles, skipped) for
    the publisher.

    Per t_8d2585d2 Blocker 1: codes sharing a server are batched into a single
    composite Bluesky post. Codes with no peer (or where the composite would
    drop them) fall back to the rich per-code format_bluesky_post path.

    Per t_fe78c8ec Blocker 1: every payload handed to the publisher MUST
    contain the full code for every code_id it claims to publish. If
    ``_format_single`` truncates a code to fit the 300-grapheme budget, the
    code_id must NOT enter the ``single_payloads`` path — otherwise live
    publish would mark it published while request_text lacks the redeemable
    string. Such entries flow into ``skipped`` instead so they remain
    unpublished and can be retried (or surfaced to the operator) on a later
    cycle.

    Args:
        unpublished: Iterable of dicts from db.get_unpublished_codes() /
            db.get_codes_needing_publish(). Each entry must have at least
            'id', 'code', and 'server'.
        min_batch_size: Minimum codes per server required to form a
            composite batch. Single-code groups go to singles.

    Returns:
        (batch_payloads, single_payloads, skipped) tuple:
          * batch_payloads — list of (code_ids, post_text) for publish_batch.
            Invariant: every code_id's full code appears in post_text (the
            format_composite_post kept_entries contract plus a defensive
            cross-check).
          * single_payloads — list of (code_id, post_text) for publish_new_codes.
            Invariant: every code_id's full code appears in post_text.
            Violating entries are routed to ``skipped`` instead.
          * skipped — list of ``{"id", "code", "reason"}`` dicts for codes
            that could not be safely published this cycle because the
            formatter could not fit the full code. These rows stay
            ``published=0`` in the DB; the next cycle (or an operator
            inspection) decides what to do with them.

    Notes:
        * Server groups with mixed-case keys are normalized to UPPER before
          batching.
        * If format_composite_post returns None (formatter rejected the
          payload), the codes flow through to singles as a safety net so
          a single malformed entry does not silently swallow the cycle.
        * If the composite formatter keeps N codes but the post text
          somehow disagrees (defense-in-depth), the whole batch is
          rejected and every entry in it flows through the single path
          where the per-entry invariant re-validates the same way.
    """
    batch_payloads: list[tuple[list[int], str]] = []
    single_payloads: list[tuple[int, str]] = []
    skipped: list[dict] = []

    def _add_single(entry: dict) -> None:
        """Append (code_id, post_text) to single_payloads iff the full
        code is in the post text. Otherwise record the entry in
        ``skipped`` so it stays unpublished this cycle.
        """
        text = _format_single(entry)
        code = entry.get("code", "") or ""
        if code and code in text:
            single_payloads.append((entry["id"], text))
        else:
            # Fail-closed: the formatter truncated the code (or returned
            # an empty string). Publishing this code_id would mark it
            # published while the post text does not carry the redeemable
            # string — a silent loss. Leave it unpublished; surface the
            # reason so the operator can decide.
            skipped.append({
                "id": entry.get("id"),
                "code": code,
                "reason": "code_truncated_to_fit_300_graphemes",
            })

    # Group by server (uppercased for safety)
    by_server: dict[str, list[dict]] = {}
    for entry in unpublished:
        server_key = str(entry.get("server", "")).upper() or "UNKNOWN"
        by_server.setdefault(server_key, []).append(entry)

    for server_key, entries in by_server.items():
        if not entries:
            continue
        batches, singles = split_into_composite_batches(
            entries, server_key, min_batch_size=min_batch_size,
        )
        # Composite batches
        for batch in batches:
            text, kept_entries = format_composite_post(batch, server_key)
            if text is None or not kept_entries:
                # Formatter rejected the batch or no codes survived the
                # 300-grapheme budget — fall back to per-code singles
                # for the whole batch (each single re-validates the
                # full-code-in-text invariant).
                for e in batch:
                    _add_single(e)
                continue
            # Defense-in-depth: verify the kept_codes contract — every
            # kept code's full string must appear in text. If the
            # formatter regresses and drops a code silently, fall back
            # to the per-code singles path for the whole batch so no
            # code is published without its string present in the post.
            missing = [
                e for e in kept_entries
                if e.get("code") and e["code"] not in text
            ]
            if missing:
                for e in batch:
                    _add_single(e)
                continue
            kept_ids = [e["id"] for e in kept_entries]
            dropped_entries = [e for e in batch if e["id"] not in kept_ids]
            batch_payloads.append((kept_ids, text))
            # Route any codes the formatter trimmed off to the single
            # path so they still get published, just not in this batch.
            for e in dropped_entries:
                _add_single(e)
        # Singles (size 1 groups, or codes rejected by the splitter)
        for e in singles:
            _add_single(e)

    return batch_payloads, single_payloads, skipped


def _format_single(entry: dict) -> str:
    """Format a single code entry with full per-code metadata."""
    return format_bluesky_post(
        code=entry["code"],
        server=entry.get("server", "UNKNOWN"),
        reward_description=entry.get("reward_description"),
        expiry_hint=entry.get("expiry_hint"),
        source_url=entry.get("source_url") or entry.get("post_url"),
        code_in_image=bool(entry.get("code_in_image")),
    )


# ── t_205d2a14 B1 — cold-start health check payload ─────────────────────
#
# Per t_205d2a14 Blocker 1, the cold-start health check post must:
#   1. Use a real first-valid code (DB or fixture) — no HEALTH* synthetic
#      placeholder. Synthetic codes hide regressions that only show up
#      against real input.
#   2. Be wrapped through the existing publisher path so dry-run writes a
#      publish_attempts row and live mode calls Bluesky.
#   3. Lead the post text with the literal marker ``[Health Check OK]``
#      so an operator watching the Bluesky feed can tell the post apart
#      from a normal code drop.
#
# These two module-level helpers (1) build the post text from a real
# extracted_codes row, and (2) locate a real row to format. The
# CodeBot method that actually publishes the post is defined further
# down so it can use the rest of the orchestrator's runtime state.


def _format_cold_start_health_post(real_entry: dict) -> str:
    """
    Format a real first-valid code into a ``[Health Check OK]`` post.

    Per t_ceabcaf6 (code bot v1.0 Step 1-4 format rewrite):
    the cold-start health check post uses the SAME v1.0 compact skeleton
    as a normal Step 7 post — the only difference is the literal
    ``[Health Check OK]`` prefix on the first line. There is no single-code
    legacy fallback to ``format_bluesky_post`` for product posts.

    t_7c3c24b1 B2 (cold-start health check 範例標示): the first three
    lines are a fixed disclaimer so a casual reader of the Bluesky
    feed can tell this is a system health-check post, not a new
    redeem-code announcement. The compact formatter still produces
    the same v1.0 skeleton as a real Step 7 post — any code shown
    below the disclaimer IS the real first-valid code from the DB,
    not a new drop. Concretely:

      * Line 1: ``[Health Check OK — System Test]``
      * Line 2: explicit "this is a system health-check post" sentence.
      * Line 3: explicit "any code shown is an example sample" sentence.
      * Line 4+: the normal v1.0 compact formatter output (one real
        code from the DB).

    The body is the output of :func:`format_cross_server_composite_post`
    on the single real entry, so the operator sees the exact format a
    real Step 7 cycle would produce (header, ``·code`` bullet,
    ``Sources:`` footer, three-language hashtag set, no
    reward/expiry/source URL leak). The ``[Health Check OK]`` marker
    does NOT count as a synthetic code (the ``SYNTHETIC_MARKERS`` test
    only matches all-caps tokens like ``HEALTH`` / ``HEALTHCHECK`` /
    ``HEALTH1``).

    Args:
        real_entry: dict with at least ``code`` and ``server``; other
            fields (reward_description, expiry_hint, source_url,
            platform) are passed through to the compact formatter for
            accurate ``Sources:`` label resolution but are NOT rendered
            into the public post text (per v1.0 contract).

    Returns:
        The full post text. Caller is responsible for fitting it into
        the 300-grapheme Bluesky budget; in practice the three-line
        disclaimer is short enough that any code under ~200 graphemes
        still fits with the compact skeleton overhead.
    """
    # t_7c3c24b1 B2: fixed three-line disclaimer prefix. The first
    # line carries the ``[Health Check OK]`` marker (kept verbatim so
    # existing feed scanners / SYNTHETIC_MARKERS checks still match);
    # the second and third lines are plain English that makes the
    # "this is a system test" intent unambiguous to a casual reader.
    disclaimer = (
        "[Health Check OK — System Test]\n"
        "This is a system health-check post. "
        "Any code shown below is an example sample, "
        "not a new redeem-code announcement."
    )
    body_text, _kept, _per_server = format_cross_server_composite_post(
        [real_entry]
    )
    # Defensive: if the compact formatter rejects the entry (e.g. a code
    # that's somehow too long), fall back to a minimal system-style
    # post that still carries the [Health Check OK] marker. The
    # fallback also keeps the disclaimer so it never looks like a
    # real code drop.
    if not body_text:
        return (
            f"{disclaimer}\n"
            f"No compact payload available for code={real_entry.get('code')!r}"
        )
    return f"{disclaimer}\n{body_text}"


def _format_cold_start_health_status_post() -> str:
    """
    Build a system-status-only cold-start health check post text.

    t_bcb75587: this is the fallback used when ``extracted_codes``
    has no row that passes ``_is_likely_redeem_code`` — e.g. a
    brand-new DB on the very first cycle, or one where every
    extracted row was multi-token prose the LLM accidentally
    wrote.

    t_7c3c24b1 B2: the post carries the same fixed three-line
    disclaimer as :func:`_format_cold_start_health_post` so a
    casual reader can tell at a glance that this is a system
    test, not a redeem-code drop. The body is a short
    system-status message; there is deliberately NO real code
    in the post (the status path fires when no eligible sample
    exists).

    Invariants (enforced by
    ``tests/test_cold_start_health_check_publish.py``):
      * Starts with ``[Health Check OK]`` so feed scanners still
        recognise the marker.
      * The three-line disclaimer is present (system health-check /
        example sample / not a new redeem-code announcement).
      * Contains no all-caps ``HEALTH*`` / ``SYNTHETIC`` tokens
        (the ``SYNTHETIC_MARKERS`` regression test would catch
        any leak).
      * Contains no real redeem code-shaped token from the DB
        (the post is system-only).
    """
    return (
        "[Health Check OK — System Test]\n"
        "This is a system health-check post. "
        "Any code shown below is an example sample, "
        "not a new redeem-code announcement.\n"
        "System status: cold-start health check. "
        "No extracted_codes sample available — the formatter "
        "and publisher wiring is alive; this is not a redeem code drop."
    )


def _find_real_cold_start_health_entry() -> dict | None:
    """
    Locate a real extracted_codes row to format as the cold-start
    health check payload.

    Strategy (t_bcb75587, contract tightened by t_4a3ba0e4 /
    t_7c3c24b1): query ``extracted_codes`` directly via
    :func:`db.get_cold_start_health_sample`. This is intentionally
    NOT the publish queue — the sample reads ``extracted_codes``
    so the health check can render against a real row, but the
    WHERE clause is scoped to rows the publish queue has already
    released. Concretely, the sample is restricted to rows where
    ``published != 0`` OR ``publish_state != 'new'``. This means
    ``baseline_suppressed`` rows (which have left the publish
    queue via the suppression gate) and already-published rows
    are both eligible sample material, while publishable rows
    (``published=0`` AND ``publish_state='new'``) are **never**
    returned as a health-check sample — using one would put a
    real, intended-to-be-published code into the
    ``[Health Check OK]`` post text and risk a downstream
    consumer silently consuming it instead of the normal Step 7
    publish. The sample path and the publish queue must remain
    disjoint; the no-publishable-fallback rule is the contract
    that keeps them so. Specifically:

      * **Eligibility filter (no publishable rows)**: the sample
        only contains rows that have left the publish queue —
        ``published != 0`` OR ``publish_state != 'new'``. This
        is the inverse of "no publish_state filter": the filter
        *does* exist, and it is what stops the sample from
        colliding with the publish queue. Publishable rows
        (``published=0`` AND ``publish_state='new'``) are
        permanently excluded; they stay in the publish queue
        and go through the normal Step 7 path on the next cycle.
      * **Suppressed rows are eligible**: ``baseline_suppressed``
        rows are exactly the rows we *do* want to surface here,
        because they have already been removed from the publish
        queue by the cold-start suppression gate. Allowing them
        keeps a fresh-DB first cycle non-empty without
        re-broadcasting anything.
      * **Already-published rows are eligible**: a row that has
        already been published is a valid real sample too — the
        health-check post is a format-and-ship proof, not a
        re-broadcast, so an already-consumed row demonstrates the
        formatter path without touching the publish queue.
      * Expiry filter still applies
        (``expiry_parsed IS NULL OR expiry_parsed > datetime('now')``)
        so the sample looks live.
      * No cross-server dedup — the health check sample just
        needs *any* real row; it is not a publish queue.

    No publishable fallback: when no eligible row exists (a
    brand-new DB, a DB whose only rows are still publishable, or
    only expired rows remain), :func:`db.get_cold_start_health_sample`
    returns ``[]`` and this helper returns ``None``. The status
    path (:func:`_format_cold_start_health_status_post`) takes
    over — that is the single escape hatch for the cold-start
    post. There is no "return publishable rows anyway" or "fall
    back to publishable rows when nothing else exists" branch;
    do not reintroduce one in future edits.

    Caller still applies ``_is_likely_redeem_code`` in Python to
    drop any non-redeem tokens the LLM might have inserted; the
    helper itself does not enforce that predicate so it stays a
    thin SQL wrapper and can be reused by callers with a different
    eligibility check.

    We do NOT insert a synthetic row for the health check — that
    would put a HEALTH-shaped placeholder into the post text and
    violate the "no HEALTH* synthetic code" contract.

    Returns:
        A dict with at least ``id``, ``code``, ``server``, plus
        ``post_url`` from the JOIN with ``raw_posts``, or ``None``
        when no eligible row passes ``_is_likely_redeem_code``
        (or the table is empty / every row is expired / every
        row is still publishable). ``None`` covers every "no
        usable sample" case uniformly — empty table, all-expired
        rows, all-non-redeem-prose, or only-publishable-rows —
        there is no re-query and no per-cause branching in the
        caller. The single call site in
        :meth:`_post_cold_start_health_check_if_first_success`
        routes a ``None`` return through
        ``self.publisher.publish_health_check_status(post_text)``
        (the system-status fallback path) and never through
        ``publish_health_check(code_id, post_text)``, so the
        status path does NOT write a ``publish_attempts`` row
        (no ``extracted_codes.id`` to key on, and inserting a
        sentinel would violate the "no HEALTH* synthetic code"
        contract). The sample path is the inverse: the helper
        returns a real row → caller formats the
        ``[Health Check OK]`` post over a real code and pushes
        it through ``publish_health_check(code_id, post_text)``,
        which writes a ``publish_attempts`` row keyed by
        ``code_id``.
    """
    try:
        rows = db.get_cold_start_health_sample()
    except sqlite3.Error as exc:
        logger.warning(
            "Cold-start health check: db.get_cold_start_health_sample "
            "raised %s: %s; skipping payload build",
            type(exc).__name__, exc,
        )
        return None

    for row in rows:
        if not isinstance(row, dict):
            continue
        code_value = row.get("code") or ""
        if _is_likely_redeem_code(code_value):
            return row
    return None


def _build_bounded_raw_json(post: dict) -> str | None:
    """Build a small, bounded JSON dict from a post's P2-A raw-payload fields.

    P2-A (audit F5): the full HTML/RSS body is NEVER persisted to the DB.
    Collectors attach three diagnostic fields to each post dict:

      * ``raw_payload_sha256``  — sha256 of the original raw body
      * ``raw_payload_excerpt`` — first N chars of the raw body (bounded
                                  by ``config.RAW_PAYLOAD_EXCERPT_MAX_CHARS``)
      * ``raw_source_kind``     — e.g. ``"nitter_rss"`` /
                                  ``"fetchrss_rss_xml"`` / ``"bahamut_html"``

    This helper serializes those into a tight JSON string (typically
    ~1.5 KB even for CJK content) that goes into ``raw_posts.raw_json``.
    If the post has no raw-payload fields (e.g. legacy test fixture that
    bypasses the collectors), returns ``None`` so the storage layer
    leaves ``raw_json`` NULL.

    t_0d202474: Wikiru JP / Fandom GL 兩條補充來源的 deterministic
    parser 需要 collector hint（``_wikiru_parser_rows`` /
    ``_fandom_active_rows`` / ``_fandom_expired_rows``）才能在
    ``assess_parser_completeness`` 守住 completeness guard。  Fresh
    Step 5 直接拿 collector 的 post dict 即可，但 resume Layer 2
    從 ``raw_posts`` 讀回時 hint 會丟失——因為這三個 field 是 collector
    內部的 transient state，不會被寫進 raw_posts row。

    為解掉這個 resume path 的 REASON_NO_HINT 退化，這個 helper 會把
    hint 一併 persist 到 ``raw_json``：

      * ``wikiru_jp`` → ``wikiru_parser_rows`` (int)
      * ``fandom_gl`` → ``fandom_active_rows`` / ``fandom_expired_rows``
        (int each)

    hint 只佔 ~30 bytes 不影響 ``raw_json`` 的 size invariant
    （< 8 KB per row）。  resume Layer 2 的 ``_restore_parser_hint``
    會從 raw_json 解回來再喂給 ``assess_parser_completeness``。

    Stability: the JSON shape is pinned by the regression test in
    ``tests/test_p2a_raw_payload_observability.py``; new keys must be
    added at the END of the dict to keep that test's assertions stable.
    """
    sha = post.get("raw_payload_sha256")
    kind = post.get("raw_source_kind")
    excerpt = post.get("raw_payload_excerpt")
    if sha is None and kind is None and excerpt is None:
        return None

    import json as _json

    bounded: dict = {
        "source_kind": kind,
        "sha256": sha,
        "excerpt": excerpt,
    }
    if excerpt is not None:
        # Recorded so the test can verify the cap without hard-coding
        # config.RAW_PAYLOAD_EXCERPT_MAX_CHARS into multiple places.
        bounded["excerpt_bytes"] = len(excerpt.encode("utf-8"))
    # t_0d202474: persist Wikiru / Fandom parser hints so resume Layer 2
    # can reconstruct the completeness guard's collector_hint dict.
    # Kept at the END of the dict to preserve P2-A test stability.
    platform = (post.get("platform") or "").lower()
    if platform == "wikiru_jp":
        wikiru_rows = post.get("_wikiru_parser_rows")
        if wikiru_rows is not None:
            bounded["wikiru_parser_rows"] = int(wikiru_rows)
    elif platform == "fandom_gl":
        active_rows = post.get("_fandom_active_rows")
        expired_rows = post.get("_fandom_expired_rows")
        if active_rows is not None:
            bounded["fandom_active_rows"] = int(active_rows)
        if expired_rows is not None:
            bounded["fandom_expired_rows"] = int(expired_rows)
    elif platform == "pockettactics_gl":
        # t_8c82b997 round-5: persist Pocket Tactics parser hint so
        # resume Layer 2's ``assess_parser_completeness`` call sees
        # the collector-asserted parser-row count. Without this
        # the resume path always degrades to REASON_NO_HINT (the
        # legacy short-circuit), which silently bypasses the drift
        # detector.
        pt_rows = post.get("_pockettactics_parser_rows")
        if pt_rows is not None:
            bounded["pockettactics_parser_rows"] = int(pt_rows)
        pt_modified = post.get("_pockettactics_article_modified_time")
        if pt_modified is not None:
            bounded["pockettactics_article_modified_time"] = pt_modified
    return _json.dumps(bounded, ensure_ascii=False)


def _restore_parser_hint(post: dict) -> dict:
    """Restore Wikiru / Fandom parser hint fields onto a post dict read
    from ``raw_posts``.

    t_0d202474: collector hint（``_wikiru_parser_rows`` /
    ``_fandom_active_rows`` / ``_fandom_expired_rows``）是 collector
    內部 transient state，不會被 ``db.upsert_raw_post`` 寫進 row。
    為了在 resume Layer 2 餵給 ``assess_parser_completeness``，
    我們把 hint persist 到 ``raw_json``；這個 helper 在 resume 端
    從 ``raw_json`` 解回 hint，overlay 回 post dict。

    永遠 in-place 修改 post（dict 通常已經在 resume Layer 2 持有
    reference），同時 return post 方便 caller chaining。

    hint 不存在時（legacy post / 沒有 P2-A 欄位）不寫任何 hint
    key，``assess_parser_completeness`` 自然走 REASON_NO_HINT
    short-circuit（既有契約）。
    """
    raw_json = post.get("raw_json")
    if not raw_json:
        return post
    try:
        import json as _json
        bounded = _json.loads(raw_json)
    except (TypeError, ValueError):
        return post
    if not isinstance(bounded, dict):
        return post
    # Restore collector hint fields using the SAME keys the collector
    # attaches to fresh posts (underscore-prefixed).  This keeps the
    # downstream ``assess_parser_completeness(...)`` call shape
    # identical to fresh Step 5.
    if "wikiru_parser_rows" in bounded:
        post["_wikiru_parser_rows"] = bounded["wikiru_parser_rows"]
    if "fandom_active_rows" in bounded:
        post["_fandom_active_rows"] = bounded["fandom_active_rows"]
    if "fandom_expired_rows" in bounded:
        post["_fandom_expired_rows"] = bounded["fandom_expired_rows"]
    # t_8c82b997 round-5: restore Pocket Tactics hint so resume
    # Layer 2's ``assess_parser_completeness`` call sees the
    # collector-asserted parser-row count. Without this restore
    # the resume path always degrades to REASON_NO_HINT (the
    # legacy short-circuit), which silently bypasses the drift
    # detector — a real wiki-structure divergence would never
    # be caught on resume.
    if "pockettactics_parser_rows" in bounded:
        post["_pockettactics_parser_rows"] = bounded[
            "pockettactics_parser_rows"
        ]
    if "pockettactics_article_modified_time" in bounded:
        post["_pockettactics_article_modified_time"] = bounded[
            "pockettactics_article_modified_time"
        ]
    return post


# ── t_3800999d: single source of parser-primary dispatch policy ──────────
# ``main.py`` fresh Step 5 and resume Layer 2 used to carry two parallel
# copies of the platform dispatch decision tree (Wikiru / Fandom /
# Pocket Tactics / Facebook / other).  Both copies derived from
# ``assess_parser_completeness`` for the wiki-class platforms and from
# ``llm_required`` per row for Facebook, and both concluded by calling
# ``db.mark_parser_handled`` + bumping the same metric.  The two trees
# drifted at the Fandom branch (the resume copy multiplies over a
# raw_json hint-restore step) and at the metric counter (the resume
# copy never bumped the partial-extractions counter for Facebook).
#
# This helper collapses them into one named function.  Both call sites
# invoke it; the caller keeps the side effects (log line, metric
# increment, ``mark_parser_handled``), so the helper can stay pure
# (no DB I/O, no metrics dict writes, no logger calls) and remain
# trivially testable.


def dispatch_parser_primary(post: dict) -> dict:
    """Decide one post's parser-primary path.

    Args:
        post: The post dict.  Both fresh Step 5 and resume Layer 2
            pass the SAME dict shape (collector hint fields live
            inline on fresh posts; the resume path restores them
            via ``_restore_parser_hint`` so the helper sees only
            the populated fields it cares about).

    Returns:
        A dict with the following keys:

        * ``parser_extractions``: ``list[dict]`` — non-empty only
          when the parser is healthy and the post short-circuits
          LLM.  Caller appends these to ``parser_extractions``.
        * ``to_llm``: ``bool`` — True iff the post must also be
          pushed to ``llm_candidates``.  When the parser is
          complete, ``to_llm`` is False; when the parser is empty
          / incomplete / partial, ``to_llm`` is True.
        * ``marker_parsername``: ``str | None`` — the label argument
          for ``db.mark_parser_handled(post_id, marker_parsername)``
          when the post is fully handled by the parser.  None when
          the post routes to LLM (fallback) and must NOT be marked.
        * ``incomplete_reason``: ``str | None`` — the
          ``assess_parser_completeness`` reason when the parser
          is incomplete / divergent.  Used by the caller to log
          a diagnostic line and bump the
          ``parser_quality_incomplete`` metric.  None when the
          call is healthy / legacy-no-hint / an unknown platform.
        * ``partial_row_count``: ``int`` — for Facebook partial
          rows (anchor present but expiry missing), the number of
          parser rows to credit against the
          ``parser_partial_extractions`` metric.  Always 0 for
          non-Facebook platforms.

    Behavior, per platform:

    * ``wikiru_jp`` / ``fandom_gl`` / ``pockettactics_gl``:
      run the deterministic parser, call
      ``assess_parser_completeness(...)`` (which already handles
      resume-style no-hint posts via ``REASON_NO_HINT`` /
      ``REASON_FANDOM_ALL_EXPIRED_LEGITIMATE``).  Complete ⇒
      short-circuit + mark_parser_handled.  Incomplete ⇒
      no marker, push to LLM with the reason.
    * ``facebook``: anchor scan.  Every row has ``llm_required==
      False`` ⇒ short-circuit + mark_parser_handled.  Some rows
      have ``llm_required==True`` ⇒ push to LLM with the partial
      row count so the caller can bump the metric.  No anchor
      ⇒ push to LLM, no metric.
    * Anything else: push to LLM, no marker, no metric.
    """
    platform = (post.get("platform") or "").lower()
    source_url = post.get("url", "") or ""
    body = post.get("text", "") or ""

    empty_outcome = {
        "parser_extractions": [],
        "to_llm": True,
        "marker_parsername": None,
        "incomplete_reason": None,
        "partial_row_count": 0,
    }

    if platform == "wikiru_jp":
        rows = wikiru_parser.parse_wikiru_page(body, source_url=source_url)
        quality = assess_parser_completeness(
            platform="wikiru_jp",
            rows=rows,
            collector_hint=post,
            source_url=source_url,
        )
        if quality.complete:
            return {
                "parser_extractions": wikiru_parser.to_extraction_results(
                    rows, post,
                ),
                "to_llm": False,
                "marker_parsername": "wikiru",
                "incomplete_reason": None,
                "partial_row_count": 0,
            }
        return {
            "parser_extractions": [],
            "to_llm": True,
            "marker_parsername": None,
            "incomplete_reason": quality.reason,
            "partial_row_count": 0,
        }

    if platform == "fandom_gl":
        rows = fandom_parser.parse_fandom_page(body, source_url=source_url)
        quality = assess_parser_completeness(
            platform="fandom_gl",
            rows=rows,
            collector_hint=post,
            source_url=source_url,
        )
        if quality.complete:
            return {
                "parser_extractions": fandom_parser.to_extraction_results(
                    rows, post, include_expired=False,
                ),
                "to_llm": False,
                "marker_parsername": "fandom",
                "incomplete_reason": None,
                "partial_row_count": 0,
            }
        return {
            "parser_extractions": [],
            "to_llm": True,
            "marker_parsername": None,
            "incomplete_reason": quality.reason,
            "partial_row_count": 0,
        }

    if platform == "pockettactics_gl":
        rows = pockettactics_parser.parse_pockettactics_page(
            body, source_url=source_url,
        )
        quality = assess_parser_completeness(
            platform="pockettactics_gl",
            rows=rows,
            collector_hint=post,
            source_url=source_url,
        )
        if quality.complete:
            return {
                "parser_extractions": (
                    pockettactics_parser.to_extraction_results(rows, post)
                ),
                "to_llm": False,
                "marker_parsername": "pockettactics",
                "incomplete_reason": None,
                "partial_row_count": 0,
            }
        return {
            "parser_extractions": [],
            "to_llm": True,
            "marker_parsername": None,
            "incomplete_reason": quality.reason,
            "partial_row_count": 0,
        }

    if platform == "facebook":
        rows = parse_facebook_post(body, source_url=source_url)
        if rows and not any(r.get("llm_required") for r in rows):
            return {
                "parser_extractions": facebook_to_extraction_results(
                    rows, post,
                ),
                "to_llm": False,
                "marker_parsername": "facebook",
                "incomplete_reason": None,
                "partial_row_count": 0,
            }
        # Partial rows (some llm_required=True) or zero rows.
        # Original behavior: push to LLM; partial rows bump
        # ``parser_partial_extractions`` by len(rows).  Empty
        # rows adds zero to the metric.
        return {
            "parser_extractions": [],
            "to_llm": True,
            "marker_parsername": None,
            "incomplete_reason": None,
            "partial_row_count": len(rows),
        }

    # Unknown platform → fall back to LLM.
    return empty_outcome


# ── t_a212d9d6 Fix #2 + #1: build trusted raw-post context lookup ─────────
# Per the audit (item 2): ``parser_extractions`` and LLM extraction dicts
# omit ``platform``; the existing ``authority_for_platform(item.get('platform',''))``
# fallback then labelled everything as Bahamut, which silently demoted
# official Facebook / Pocket Tactics rows in the reconciliation. The
# fix: build a ``post_id → {platform, source_authority}`` lookup from
# ``raw_posts`` (the trusted collector-asserted platform) ONCE per
# Step 5 / resume Layer 2 call, and use it to derive the authority for
# every observation in that cycle. Source authority is a *closed ladder*
# on platform; we compute it from the trusted platform string so a
# downstream caller can never read a Bahamut authority from an item that
# actually came from a Facebook post.


def build_post_context_lookup(
    post_ids: list[str],
    *,
    fallback_raw_posts: list[dict] | None = None,
) -> dict[str, dict]:
    """Return ``{post_id: {"platform": ..., "source_authority": ...}}``.

    Sources, in order:

      1. ``fallback_raw_posts`` — a list of dicts that already contain
         ``id`` + ``platform`` (e.g. the ``needing_llm`` / ``all_posts``
         lists the pipeline already holds in memory). Avoids the DB
         round-trip when the caller already has the data.
      2. ``db.get_raw_posts_by_ids`` — a one-shot SQLite lookup of the
         remaining post_ids not covered by the fallback list. Used when
         the caller does not already carry the rows in memory (e.g. the
         resume path).

    The returned ``source_authority`` is the closed-ladder mapping
    (:func:`collectors.source_authority.authority_for_platform`); an
    unknown platform maps to ``"bahamut"`` so a missing row never silently
    beats a known source.

    The lookup is deterministic, read-only, and has no side effects —
    it's safe to call from both fresh Step 5 and resume Layer 2 with no
    behavioural divergence.
    """
    out: dict[str, dict] = {}
    # 1. Fallback in-memory rows — usually the ``needing_llm`` /
    #    ``all_posts`` lists already carry ``platform``.
    if fallback_raw_posts:
        for post in fallback_raw_posts:
            pid = post.get("id", "")
            if not pid:
                continue
            platform = post.get("platform", "") or ""
            out[pid] = {
                "platform": platform,
                "source_authority": authority_for_platform(platform),
            }
    # 2. DB lookup for any post_id still missing.
    missing = [pid for pid in post_ids if pid and pid not in out]
    if missing:
        rows = db.get_raw_posts_by_ids(missing)
        for row in rows:
            platform = row.get("platform", "") or ""
            out[row["id"]] = {
                "platform": platform,
                "source_authority": authority_for_platform(platform),
            }
    return out


def _build_observation_rows(
    all_extracted: list[dict],
    post_context: dict[str, dict],
) -> list[dict]:
    """Flatten every extraction item into ``(code, server, ...)`` rows.

    t_a212d9d6 Fix #1: the per-item loop in Step 5 / resume Layer 2 used
    to call ``reconcile_same_cycle_observations`` for EACH item in
    isolation, so observations from distinct sources never coexisted in
    the same bucket — a Bahamut item processed before a Facebook item
    would silently win because the Bahamut bucket was the only bucket.
    The fix is to flatten the cycle's observations first, then reconcile
    ONCE globally.

    t_a212d9d6 Fix #2: authority comes from the trusted ``post_context``
    lookup (keyed by post_id, populated from ``raw_posts.platform``),
    NOT from the untrusted extraction output's ``item.get("platform")``
    field (which the parsers / LLM extractor don't fill in).

    The output rows are ready to be passed directly to
    :func:`collectors.reconcile_same_cycle.reconcile_same_cycle_observations`.
    """
    observations: list[dict] = []
    for item in all_extracted:
        if not item.get("has_code"):
            continue
        post_id = item.get("post_id", "")
        ctx = post_context.get(post_id) or {}
        source_authority = ctx.get("source_authority") or authority_for_platform("")
        # Item's display fields (server / reward / expiry / source_url) stay
        # verbatim so the reconciler's tiebreaker still compares field
        # quality correctly. We only override the source_authority to the
        # trusted raw-post value.
        server = normalize_server(item.get("server", "") or "")
        for code_str in item.get("codes_found", []):
            observations.append({
                "code": code_str,
                "code_normalized": normalize_code(code_str),
                "server": server,
                "expiry_hint": item.get("expiry_hint") or "",
                "reward_description": item.get("reward_description") or "",
                "source_url": item.get("source_url") or "",
                "source_authority": source_authority,
                "post_id": post_id,
            })
    return observations


class CodeBot:
    """Orchestrate the full code-bot pipeline."""

    def __init__(self):
        # Initialise DB
        db.init_db()
        logger.info("Database initialised at %s", config.DB_PATH)

        self.twitter_collector = TwitterCollector()
        self.facebook_collector = FacebookCollector()
        self.bahamut_collector = BahamutCollector()
        # t_80117418: t_89f6418c 後續 — 兩條「補充來源」collector 接好
        # 後，CodeBot 從原本 3 條 source 擴展為 5 條（per
        # ``main_policy.SOURCE_NAME_*``）。失敗時
        # ``_wikiru_ok`` / ``_fandom_ok`` 維持 False，並由
        # ``_update_checkpoints`` 統一 append
        # ``wikiru_source_unavailable`` / ``fandom_source_unavailable``
        # 進 ``pipeline_runs.source_unavailable``。
        self.wikiru_collector = WikiruCollector()
        self.fandom_collector = FandomCollector()
        # t_e99d6284: Pocket Tactics is the GL attributable-guide
        # source selected by the Bahamut-replacement investigation.
        # It joins the existing 5-source set as a 6th source (still
        # ranked below the public wiki / official / Wikiru / Fandom
        # tier for the same-cycle reconciliation).
        self.pockettactics_collector = PocketTacticsCollector()
        self.llm_filter = LLMFineFilter()
        self.publisher = BlueskyPublisher()

        # Pipeline run id — None until a cycle starts
        self._run_id: int | None = None

        # Collector success tracking for fail-closed checkpoint updates (spec §5.3)
        self._twitter_ok: bool = False
        self._facebook_ok: bool = False
        self._bahamut_ok: bool = False
        # Last collector diagnostic is in-memory cycle state only. It lets
        # production probes distinguish a fail-closed empty return from a
        # healthy empty source without mutating the prior checkpoint.
        self._bahamut_error: str | None = None
        # t_80117418: 兩條「補充來源」對應的 ok 旗標。預設 False，
        # 由 ``_collect_wikiru`` / ``_collect_fandom`` 開頭 reset，
        # 成功後設 True。read by ``_update_checkpoints`` 走
        # ``main_policy.compute_source_unavailable_tags(...,
        # wikiru_ok=, fandom_ok=)`` 決定是否要 append
        # ``wikiru_source_unavailable`` / ``fandom_source_unavailable``。
        self._wikiru_ok: bool = False
        self._fandom_ok: bool = False
        # t_e99d6284: Pocket Tactics 同樣有 ok 旗標。預設 False，
        # ``_collect_pockettactics`` 開頭 reset；成功後設 True。
        # ``_update_checkpoints`` 根據旗標決定是否 append
        # ``pockettactics_source_unavailable``。
        self._pockettactics_ok: bool = False
        # H1: per-server Nitter outage signal set by ``_collect_twitter``
        # from the 4-tuple ``fetch_recent_tweets`` return. Read by
        # ``_update_checkpoints`` to emit
        # ``nitter_GL_source_unavailable`` / ``nitter_JP_source_unavailable``
        # into ``pipeline_runs.source_unavailable``. Reset to ``[]`` at
        # the top of every cycle so a stale signal from a previous
        # cycle cannot leak.
        self._twitter_unavailable_servers: list[str] = []

        # Health check state (t_f8b16b11 Blocker 2 / F3): the first run_cycle()
        # in this process publishes a one-shot health check post so the
        # operator can confirm the formatter path is wired into the live
        # pipeline. Persisted across restarts via the settings table so
        # every fresh container publishes exactly one health check, never
        # spam.
        self._health_check_already_published: bool = db.get_setting(
            "health_check_posted_v1", "0"
        ) == "1"

    def run_cycle(self) -> bool:
        """
        Execute one full collection→filter→extract→publish cycle.

        Returns:
            True if the cycle completed without errors; False otherwise.
            Callers (e.g. smoke-test scripts) should check this return value
            and exit non-zero on False so failures are not reported as success.
        """
        run_id = db.start_pipeline_run()
        self._run_id = run_id
        logger.info("=== Starting cycle (run_id=%d) ===", run_id)

        metrics = {
            "posts_collected": 0,
            "posts_new": 0,
            "posts_coarse_passed": 0,
            "llm_batches": 0,
            "codes_inserted": 0,
            "published_count": 0,
        }
        error_msg: str | None = None
        # Collector source_unavailable tracking (set by _update_checkpoints)
        self._source_unavailable: list[str] = []
        # H1: per-server Nitter outage signal. Reset at the top of
        # every cycle so a stale signal from a previous cycle
        # doesn't leak into the next one — the
        # ``_collect_twitter`` wrapper also resets it locally for
        # defense in depth, but doing it here too means even a code
        # path that skips ``_collect_twitter`` (e.g. an early
        # exception) leaves the field in a known state.
        self._twitter_unavailable_servers = []
        # P1-A: cycle-level LLM attempt/success counters, accumulated across
        # resume Layer 2 and in-cycle Step 5. Used by _update_llm_fail_streak
        # to detect 3-consecutive all-LLM-fail cycles.
        cycle_llm_attempted: int = 0
        cycle_llm_succeeded: int = 0

        # t_2b0f061a: pre-load the Bahamut checkpoint BEFORE the resume path
        # so resume Layer 2 can apply the cold-start baseline suppression
        # gate. The flag stays sticky for the whole cycle: if the checkpoint
        # was None at the start, every Bahamut synthetic post whose codes
        # get extracted this cycle (Step 5 + resume Layer 2) is tagged
        # publish_state='baseline_suppressed' so it never enters the
        # publish queue — not in this cycle, not in any future cycle.
        # This fixes the "5YRBRF9 / GACHAGAMING1999 mislabeled as New"
        # regression reported by Kal'tsit.
        bahamut_checkpoint = self._load_bahamut_checkpoint()
        # ``_load_bahamut_checkpoint`` returns the legacy raw-hash value via
        # the ``last_seen_text_sha256`` alias. Cold-start suppression only
        # applies when there is *no* checkpoint row at all (a fresh DB or
        # wiped pipeline_checkpoints), not when a legacy row survives.
        is_cold_start_bahamut: bool = (
            bahamut_checkpoint is None
            or not self._has_bahamut_semantic_checkpoint()
        )
        # t_7c3c24b1 B2: Wikiru JP / Fandom GL 兩條 wiki / promo page
        # 來源同樣是 in-place edit 的長青頁面，與 Bahamut 共用同一份
        # cold-start baseline suppression 機制。Checkpoints 由 Step 1
        # 預載，flag 黏住整個 cycle：當 checkpoint 為 None，wikiru_jp /
        # fandom_gl 平台的首批 code 全標 publish_state='baseline_suppressed'，
        # reason 分別為 ``wikiru_cold_start_baseline`` /
        # ``fandom_cold_start_baseline``。傳給 resume Layer 2，讓
        # 上一輪 crashed-mid-extract 的 resume 也走同樣 suppression。
        wikiru_checkpoint = self._load_wikiru_checkpoint()
        fandom_checkpoint = self._load_fandom_checkpoint()
        # t_e99d6284: Pocket Tactics is an in-place-edit evergreen
        # page like Bahamut / Wikiru / Fandom — same cold-start
        # baseline-suppression mechanic applies. Load the checkpoint
        # BEFORE the resume path so the cold-start flag is sticky for
        # the whole cycle.
        pockettactics_checkpoint = self._load_pockettactics_checkpoint()
        is_cold_start_wikiru: bool = (wikiru_checkpoint is None)
        is_cold_start_fandom: bool = (fandom_checkpoint is None)
        is_cold_start_pockettactics: bool = (
            pockettactics_checkpoint is None
        )

        try:
            # ── Step 0: Resume — recover posts stuck at intermediate stages ─────
            # Before collecting new posts, clear any backlog from a previous
            # interrupted cycle. Each layer updates post state so the same post
            # is not processed twice in one cycle.
            # t_f8b16b11 F2: capture any LLM batch failures from the resume
            # path BEFORE Step 5 resets the LLM filter's per-call state.
            # t_c2fe4465: unpack the new tuple return (failures, deferred_ids).
            # resume_failures drives fail-closed LLM error handling.
            # resume_deferred_ids are codes resume processed this cycle but
            # omitted due to 300-grapheme overflow — Step 7 must exclude them.
            # t_2b0f061a: pass the cold-start flag so resume Layer 2 also
            # applies the baseline suppression gate for Bahamut posts.
            # t_7c3c24b1 B2: also pass the Wikiru / Fandom cold-start
            # flags so resume Layer 2 (parser-primary) applies the
            # same baseline suppression gate to those two platforms.
            resume_failures, resume_deferred_ids = self._recover_incomplete_posts(
                metrics,
                is_cold_start_bahamut=is_cold_start_bahamut,
                is_cold_start_wikiru=is_cold_start_wikiru,
                is_cold_start_fandom=is_cold_start_fandom,
                is_cold_start_pockettactics=is_cold_start_pockettactics,
            )
            # P1-A: accumulate LLM cycle stats from resume Layer 2 BEFORE
            # the Step 5 call resets the LLM filter's per-call state.
            resume_attempted = getattr(
                self.llm_filter, "last_batches_attempted", 0
            ) or 0
            resume_succeeded = getattr(
                self.llm_filter, "last_batches_succeeded", 0
            ) or 0
            cycle_llm_attempted += resume_attempted
            cycle_llm_succeeded += resume_succeeded
            metrics["llm_batches_succeeded"] = (
                metrics.get("llm_batches_succeeded", 0)
                + resume_succeeded
            )
            if resume_failures:
                # The resume path ran the LLM but at least one batch was
                # lost. Surface this even if Step 5 (the in-cycle LLM
                # call) does not run — e.g. when collectors brought back
                # no new posts and there is nothing else to extract.
                # Without this, a network outage during a previous cycle
                # could leave a resume failure permanently invisible.
                error_msg = _format_llm_batch_failure_error(
                    error_msg, resume_failures, resume_attempted,
                    prefix="llm_extraction_failed(resume)",
                    logger=logger,
                    metrics=metrics,
                    source="Resume",
                )
            else:
                metrics["llm_batches_attempted"] = (
                    metrics.get("llm_batches_attempted", 0)
                    + resume_attempted
                )

            # ── Step 1: Load checkpoints for Twitter / Facebook (BEFORE collectors) ─
            # t_2b0f061a: Bahamut checkpoint was already loaded above (before
            # resume) so the cold-start flag could be computed. Re-loading
            # here would be redundant — reuse the value.
            # t_80117418: Wikiru / Fandom checkpoints 也在 run_cycle 開頭
            # 載入了（為了 cold-start flag 計算）— collector 透過
            # content sha256 比對決定要不要 emit post。Step 1 不再重複
            # 載入，直接用 run_cycle 開頭預載的值。
            twitter_checkpoint = self._load_twitter_checkpoint()
            facebook_checkpoint = self._load_facebook_checkpoint()

            # ── Step 2: Collect ──────────────────────────────────────────────
            twitter_posts, twitter_checkpoint_update = self._collect_twitter(twitter_checkpoint)
            facebook_posts, facebook_checkpoint_update = self._collect_facebook(facebook_checkpoint)
            bahamut_posts, bahamut_checkpoint_update = self._collect_bahamut(bahamut_checkpoint)
            # t_80117418: 兩條補充來源 collector 呼叫。失敗時
            # ``_wikiru_ok`` / ``_fandom_ok`` 維持 False，wrapper 會
            # log warning 並回 ([], None)；走原 3 條 collector
            # fail-closed 模式。
            wikiru_posts, wikiru_checkpoint_update = self._collect_wikiru(wikiru_checkpoint)
            fandom_posts, fandom_checkpoint_update = self._collect_fandom(fandom_checkpoint)
            # t_e99d6284: Pocket Tactics 6th source — collected
            # alongside the others. ``_pockettactics_ok`` reflects a
            # clean fetch (HTTP 200 + parser returned non-empty rows);
            # structural drift raises ValueError from the wrapper which
            # sets ``_pockettactics_ok = False`` so the source is
            # marked unavailable but the cycle continues.
            pockettactics_posts, pockettactics_checkpoint_update = (
                self._collect_pockettactics(pockettactics_checkpoint)
            )

            # t_2b0f061a: build a set of Bahamut synthetic post_ids so Step 5
            # can apply the cold-start baseline suppression gate per-code
            # without an extra raw_posts lookup per extracted item. The set
            # is empty when Bahamut produced no posts this cycle (no
            # checkpoint update, or unchanged content) — those cycles don't
            # need to suppress anything.
            bahamut_post_ids: set[str] = {
                p["id"] for p in bahamut_posts if p.get("id")
            }
            # t_7c3c24b1 B2: same post-id set trick for Wikiru JP /
            # Fandom GL. The cold-start baseline suppression gate
            # needs to know "did this code come from a Wikiru /
            # Fandom post observed during this cold-start cycle?" —
            # using a set keeps the lookup O(1) inside the per-code
            # loop further down.
            wikiru_post_ids: set[str] = {
                p["id"] for p in wikiru_posts if p.get("id")
            }
            fandom_post_ids: set[str] = {
                p["id"] for p in fandom_posts if p.get("id")
            }
            # t_e99d6284: same post-id set trick for Pocket Tactics
            # GL — the cold-start baseline suppression gate needs to
            # know "did this code come from a Pocket Tactics post
            # observed during this cold-start cycle?".
            pockettactics_post_ids: set[str] = {
                p["id"] for p in pockettactics_posts if p.get("id")
            }
            # is_cold_start_bahamut is sticky: if the checkpoint was None at
            # the start, this is the first observation and every newly
            # extracted Bahamut code is a baseline candidate, not a new
            # code. We do NOT clear the flag when the collector returns
            # unchanged content (the cold-start is about the *first*
            # observation of the thread, not just this cycle's delta).
            if is_cold_start_bahamut and bahamut_checkpoint_update is not None and bahamut_post_ids:
                logger.info(
                    "Bahamut cold-start baseline suppression ENABLED for this cycle: "
                    "checkpoint was None at start, %d new synthetic post(s) observed; "
                    "extracted codes will be tagged publish_state='baseline_suppressed' "
                    "and excluded from the publish queue.",
                    len(bahamut_post_ids),
                )
            # t_7c3c24b1 B2: same log line for Wikiru / Fandom so the
            # operator can confirm the cold-start gate fired.
            if is_cold_start_wikiru and wikiru_checkpoint_update is not None and wikiru_post_ids:
                logger.info(
                    "Wikiru JP cold-start baseline suppression ENABLED for this cycle: "
                    "checkpoint was None at start, %d new synthetic post(s) observed; "
                    "extracted codes will be tagged publish_state='baseline_suppressed' "
                    "and excluded from the publish queue.",
                    len(wikiru_post_ids),
                )
            if is_cold_start_fandom and fandom_checkpoint_update is not None and fandom_post_ids:
                logger.info(
                    "Fandom GL cold-start baseline suppression ENABLED for this cycle: "
                    "checkpoint was None at start, %d new synthetic post(s) observed; "
                    "extracted codes will be tagged publish_state='baseline_suppressed' "
                    "and excluded from the publish queue.",
                    len(fandom_post_ids),
                )
            # t_e99d6284: same log line for Pocket Tactics so the
            # operator can confirm the cold-start gate fired.
            if is_cold_start_pockettactics and pockettactics_checkpoint_update is not None and pockettactics_post_ids:
                logger.info(
                    "Pocket Tactics GL cold-start baseline suppression ENABLED for this cycle: "
                    "checkpoint was None at start, %d new synthetic post(s) observed; "
                    "extracted codes will be tagged publish_state='baseline_suppressed' "
                    "and excluded from the publish queue.",
                    len(pockettactics_post_ids),
                )

            all_posts = twitter_posts + facebook_posts + bahamut_posts + wikiru_posts + fandom_posts + pockettactics_posts
            metrics["posts_collected"] = len(all_posts)
            logger.info(
                "Collected %d posts (Twitter: %d, Facebook: %d, Bahamut: %d, "
                "Wikiru: %d, Fandom: %d, PocketTactics: %d)",
                len(all_posts),
                len(twitter_posts), len(facebook_posts), len(bahamut_posts),
                len(wikiru_posts), len(fandom_posts), len(pockettactics_posts),
            )

            if not all_posts:
                logger.info("No new posts; cycle complete.")
                # t_80117418: 5 條來源 checkpoint update 一併推進
                # （即使都沒新 post，也要走 main_policy.decide_checkpoint_actions
                # 5 條 tuple 流程）。Wikiru / Fandom 在
                # update=None 預設下不會 save。
                # t_e99d6284: 6 條來源 — 帶上 pockettactics_update。
                self._update_checkpoints(
                    twitter_checkpoint_update,
                    facebook_checkpoint_update,
                    bahamut_checkpoint_update,
                    wikiru_update=wikiru_checkpoint_update,
                    fandom_update=fandom_checkpoint_update,
                    pockettactics_update=pockettactics_checkpoint_update,
                )
                return True

            # ── Step 3: Write to DB (upsert_raw_post returns inserted/duplicate) ─
            posts_new = 0
            posts_to_filter = []  # Only newly inserted posts go to coarse filter
            for post in all_posts:
                # P2-A (audit F5): wire the bounded raw-payload metadata
                # (sha256 + excerpt + source kind) into ``raw_json`` so
                # the row carries enough diagnostic context to debug
                # upstream format drift without storing the full
                # HTML/RSS body. ``_build_bounded_raw_json`` returns
                # ``None`` for posts that bypassed the collectors
                # (e.g. legacy test fixtures), in which case the
                # storage layer leaves ``raw_json`` NULL.
                raw_json = _build_bounded_raw_json(post)
                result = db.upsert_raw_post(
                    post_id=post["id"],
                    server=post["server"],
                    account=post["account"],
                    platform=post["platform"],
                    text=post["text"],
                    created_at=post["created_at"],
                    is_retweet=post.get("is_retweet", False),
                    has_image=post.get("has_image", False),
                    url=post.get("url"),
                    raw_json=raw_json,
                )
                if result.get("inserted"):
                    posts_new += 1
                    posts_to_filter.append(post)
            metrics["posts_new"] = posts_new

            if not posts_to_filter:
                logger.info("No new posts to filter; cycle complete.")
                # Still update checkpoints if collectors succeeded (no new posts is not a failure)
                # t_80117418: 5 條來源全部帶入。
                # t_e99d6284: 6 條來源 — 帶上 pockettactics_update。
                self._update_checkpoints(
                    twitter_checkpoint_update,
                    facebook_checkpoint_update,
                    bahamut_checkpoint_update,
                    wikiru_update=wikiru_checkpoint_update,
                    fandom_update=fandom_checkpoint_update,
                    pockettactics_update=pockettactics_checkpoint_update,
                )
                return True

            # ── Step 4: Coarse filter (newly inserted posts only — no duplicates) ───
            candidates = []
            for post in posts_to_filter:
                result = coarse_filter(
                    text=post["text"],
                    is_retweet=post.get("is_retweet", False),
                    has_image=post.get("has_image", False),
                    platform=post.get("platform", ""),
                )
                db.upsert_coarse_filter_result(
                    post_id=post["id"],
                    score=result["score"],
                    signals=result["matched_signals"],
                    passed=result["passed"],
                )
                if result["verdict"] == "passed":
                    candidates.append(post)
                    logger.debug("  PASS: %s (score=%d) — %.80s", post["id"], result["score"], post["text"])
                else:
                    logger.debug("  %s: %s (score=%d)", result["verdict"], post["id"], result["score"])

            metrics["posts_coarse_passed"] = len(candidates)
            logger.info(
                "Coarse filter: %d passed, %d held/discarded",
                len(candidates), len(posts_to_filter) - len(candidates),
            )

            # ── Step 5: LLM fine filter ───────────────────────────────────────
            # t_3800999d: parser-primary / completion-marker / partial-row
            # dispatch is the SAME across fresh Step 5 and resume Layer 2;
            # the decision tree lives in ``dispatch_parser_primary(post)``
            # (defined above).  Both call sites apply the helper's outcome
            # and the helper's contract keeps the existing side effects
            # (DB marker, log, metric, parser_extractions / llm_candidates
            # appends) semantically identical.
            parser_extractions: list[dict] = []
            llm_candidates: list[dict] = []
            # t_cdaf93c5 B1: collect parser-handled marker INTENT in the
            # dispatch loop rather than calling ``db.mark_parser_handled``
            # immediately. The marker write belongs AFTER the canonical
            # winner insert + provenance recording commit — a fault in
            # either persistence step must NOT leave a post falsely
            # marked complete (the audit's durable-before-complete
            # contract). The intent tuple ``(post_id, parser_label)`` is
            # flushed in the same AFTER-insert block where
            # ``bahamut_parser_ids`` markers are written below.
            parser_marker_intents: list[tuple[str, str]] = []
            if candidates:
                for post in candidates:
                    out = dispatch_parser_primary(post)
                    if out["parser_extractions"]:
                        parser_extractions.extend(out["parser_extractions"])
                    if out["partial_row_count"]:
                        metrics["parser_partial_extractions"] = (
                            metrics.get("parser_partial_extractions", 0)
                            + out["partial_row_count"]
                        )
                    if out["to_llm"]:
                        llm_candidates.append(post)
                    if out["marker_parsername"]:
                        parser_marker_intents.append(
                            (post.get("id", ""), out["marker_parsername"]),
                        )
                    if out["incomplete_reason"]:
                        logger.warning(
                            "t_22a7356d W3 %s parser incomplete "
                            "for post_id=%s reason=%s; falling back "
                            "to LLM (no mark_parser_handled).",
                            (post.get("platform") or "").lower(),
                            post.get("id", ""), out["incomplete_reason"],
                        )
                        metrics["parser_quality_incomplete"] = (
                            metrics.get("parser_quality_incomplete", 0) + 1
                        )
            if llm_candidates:
                extracted = self.llm_filter.extract_codes(llm_candidates)
            else:
                # t_80117418: 全部 candidates 都由 parser 解掉時
                # （例如本 cycle 只有 Wikiru / Fandom 兩個新 post
                # 且 parser 全有 row），LLM 走「no candidates」路徑 —
                # ``extract_codes([])`` 在 fine_filter 內會回空 list
                # 且不計 batch。下方 metrics / log 仍記 0 batch
                # 以反映「本週期 LLM 未運作」。
                extracted = []
            # t_80117418: all_extracted = parser_extractions + LLM
            # extracted，順序為 deterministic 結果優先（per
            # to_extraction_results 的 emit 順序：wikiru / fandom
            # 在 LLM 結果之前，DB 不在乎順序）。後續 DB insert / log
            # 都 iterate over ``all_extracted``。
            all_extracted = parser_extractions + extracted
            # 為了向後相容既有 tests / log 訊息，``extracted`` 仍保留
            # 為 LLM-only list（不含 parser_extractions）。
            #
            # t_7ba66bcd: also surface deterministic parser counts
            # separately so the cycle log no longer collapses the
            # ``951 rows / 57 posts`` figure into a single ambiguous
            # ``X/Y candidate(s)`` number. The previous line read:
            #   "LLM extracted results for 951/57 candidates"
            # which made the audit's "no `951/57 candidate(s)`
            # ambiguity" requirement impossible to satisfy — a
            # deterministic-parser pass emitting 951 rows is not an
            # LLM extraction, and the log needs to say so explicitly.
            # We snapshot parser-extracted row counts before the LLM
            # block so the summary reads:
            #   * parser_posts / parser_rows — deterministic per the
            #     parser_extractions list (wikiru / fandom / pt / fb)
            #   * llm_input_posts / llm_rows / llm_batches — LLM only
            bahamut_parser_ids: set[str] = set()
            direct_parser_rows = len(parser_extractions)
            parser_post_ids = {
                str(item.get("post_id", ""))
                for item in parser_extractions
                if item.get("post_id")
            }
            if llm_candidates:
                metrics["llm_batches"] = getattr(self.llm_filter, "_batches_count", 0)
                # t_f8b16b11 F2: surface batch failures so the cycle fails
                # closed. main.py is the single point of truth for the
                # run_cycle() return value; it has to read the LLM
                # filter's per-call failure list and reflect it into
                # error_msg. Without this, a cycle that lost every batch
                # to network errors would still report "done" and
                # silently drop the failed posts.
                failed = getattr(self.llm_filter, "last_extraction_failures", []) or []
                attempted = getattr(self.llm_filter, "last_batches_attempted", 0) or 0
                succeeded = getattr(self.llm_filter, "last_batches_succeeded", 0) or 0
                # t_7ba66bcd: collect the Bahamut parser-handled IDs the
                # LLM filter surfaced so we can record the completion
                # marker AFTER the insert loop commits. Doing it
                # inside ``extract_codes`` would write the marker
                # before the canonical extracted_codes rows exist —
                # a crash in between would silently drop the codes on
                # the next cycle (the original production-run-120
                # regression).
                bahamut_parser_ids = set(
                    getattr(self.llm_filter, "last_parser_handled_ids", set()) or set()
                )
                # P1-A: accumulate Step 5 LLM cycle stats. The resume
                # contribution is already in cycle_llm_attempted/
                # cycle_llm_succeeded (snapshot read above).
                cycle_llm_attempted += attempted
                cycle_llm_succeeded += succeeded
                # t_7ba66bcd: metrics expose deterministic-parser
                # counts separately so the next audit can verify the
                # "no `951/57 candidate(s)` ambiguity" contract. A
                # future metrics test asserts on these keys directly.
                bahamut_parser_rows = int(getattr(
                    self.llm_filter, "last_bahamut_parser_rows", 0,
                ) or 0)
                llm_input_posts = int(getattr(
                    self.llm_filter,
                    "last_llm_input_posts",
                    len(llm_candidates),
                ) or 0)
                llm_result_rows = int(getattr(
                    self.llm_filter,
                    "last_llm_result_rows",
                    len(extracted),
                ) or 0)
                total_parser_rows = direct_parser_rows + bahamut_parser_rows
                total_parser_posts = len(parser_post_ids | bahamut_parser_ids)

                metrics["deterministic_parser_rows"] = total_parser_rows
                metrics["deterministic_parser_posts"] = total_parser_posts
                metrics["bahamut_deterministic_parser_rows"] = (
                    bahamut_parser_rows
                )
                metrics["bahamut_deterministic_parser_posts"] = len(
                    bahamut_parser_ids
                )
                metrics["llm_input_posts"] = llm_input_posts
                metrics["llm_rows"] = llm_result_rows
                logger.info(
                    "Step 5 extraction: deterministic parser_rows=%d "
                    "(direct_rows=%d, parser_posts=%d, "
                    "bahamut_deterministic_posts=%d); LLM rows=%d "
                    "for %d input posts (batches: %d/%d succeeded, "
                    "%d failed)",
                    total_parser_rows,
                    direct_parser_rows,
                    total_parser_posts,
                    len(bahamut_parser_ids),
                    llm_result_rows,
                    llm_input_posts,
                    succeeded,
                    attempted,
                    len(failed),
                )
                if failed:
                    error_msg = _format_llm_batch_failure_error(
                        error_msg, failed, attempted,
                        prefix="llm_extraction_failed",
                        logger=logger,
                        metrics=metrics,
                        source="Step 5",
                    )
            else:
                # t_7ba66bcd: same separation for the no-LLM branch
                # — the previous "0/0" framing hid the fact that the
                # cycle was entirely parser-driven. The summary now
                # explicitly distinguishes the deterministic counts.
                metrics["deterministic_parser_rows"] = direct_parser_rows
                metrics["deterministic_parser_posts"] = len(parser_post_ids)
                metrics["llm_input_posts"] = 0
                metrics["llm_rows"] = 0
                logger.info(
                    "Step 5 extraction: deterministic parser_rows=%d "
                    "(parser_posts=%d, bahamut_deterministic_posts=0); "
                    "no LLM candidates this cycle (all %d handled by "
                    "deterministic parser).",
                    direct_parser_rows, len(parser_post_ids), len(candidates),
                )

            # t_a212d9d6 Fix #1 + #2 + #4: flatten the cycle's
            # observations, reconcile once globally, then insert
            # winners. The previous code called the reconciler inside
            # the ``for item in all_extracted`` loop, so observations
            # from distinct sources never coexisted in the same
            # ``(code, server)`` bucket — a Bahamut item processed
            # before a Facebook item would silently win because the
            # Bahamut bucket was the only bucket. The fix is to
            # flatten everything first, then reconcile once.
            #
            # Source authority is derived from the trusted
            # ``raw_posts.platform`` column via
            # ``build_post_context_lookup`` (Fix #2). The extraction
            # items don't carry ``platform`` — both the deterministic
            # parser ``to_extraction_results`` helpers and the LLM
            # extractor skip it — so reading
            # ``item.get("platform", "")`` previously returned ``""``
            # and every row collapsed to ``"bahamut"`` authority.
            #
            # Provenance (Fix #4): when a winner loses to an existing
            # canonical row (duplicate insert returns False), the
            # helper records a provenance row keyed by ``(code_id,
            # post_id)`` so the multi-source observation is durable.
            post_ids = [
                item.get("post_id", "") for item in all_extracted
                if item.get("post_id")
            ]
            post_context = build_post_context_lookup(
                post_ids,
                fallback_raw_posts=list(all_posts),
            )
            observations = _build_observation_rows(all_extracted, post_context)
            cycle_winners = (
                reconcile_same_cycle_observations(observations)
                if observations else []
            )
            # Pre-compute cold-start suppression reason for each
            # post_id so the insert loop stays flat.
            cold_start_suppression: dict[str, str] = {}
            if is_cold_start_bahamut and bahamut_post_ids:
                for pid in bahamut_post_ids:
                    cold_start_suppression[pid] = "bahamut_cold_start_baseline"
            if is_cold_start_wikiru and wikiru_post_ids:
                for pid in wikiru_post_ids:
                    cold_start_suppression[pid] = "wikiru_cold_start_baseline"
            if is_cold_start_fandom and fandom_post_ids:
                for pid in fandom_post_ids:
                    cold_start_suppression[pid] = "fandom_cold_start_baseline"
            if is_cold_start_pockettactics and pockettactics_post_ids:
                for pid in pockettactics_post_ids:
                    cold_start_suppression[pid] = "pockettactics_cold_start_baseline"

            for winner in cycle_winners:
                code_str = winner.get("code", "")
                if not code_str:
                    continue
                # Loser observations whose post_id is not the
                # winner's post_id stay recorded as PROVENANCE only —
                # the canonical row's expiry / reward / source_url
                # are NEVER overwritten by a lower-authority source.
                winner_post_id = winner.get("post_id", "")
                winner_authority = (
                    post_context.get(winner_post_id, {}).get(
                        "source_authority"
                    )
                    or winner.get("source_authority")
                    or authority_for_platform("")
                )
                item_reward = str(
                    winner.get("reward_description") or ""
                )
                item_expiry_hint = str(winner.get("expiry_hint") or "")
                item_source_url = str(winner.get("source_url") or "")
                suppressed_reason = cold_start_suppression.get(winner_post_id)
                # Build the canonical insert kwargs. The
                # ``insert_extracted_code_with_provenance`` helper
                # returns ``{"inserted": bool, "provenance_recorded":
                # bool, "code_id": int}`` so the caller can distinguish
                # a fresh canonical row from a provenance-only update.
                result = db.insert_extracted_code_with_provenance(
                    post_id=winner_post_id,
                    code=code_str,
                    server=winner.get("server", "UNKNOWN"),
                    source_authority=winner_authority,
                    reward_description=item_reward,
                    expiry_hint=item_expiry_hint,
                    code_in_image=False,
                    confidence=None,
                    source_url=item_source_url,
                    publish_state=(
                        "baseline_suppressed"
                        if suppressed_reason is not None else None
                    ),
                    publish_suppressed_reason=suppressed_reason,
                )
                if result["inserted"]:
                    metrics["codes_inserted"] += 1
                    if suppressed_reason is not None:
                        logger.info(
                            "  New code (BASELINE SUPPRESSED, %s): %s [%s] — "
                            "first snapshot, not eligible for publish",
                            suppressed_reason, code_str,
                            winner.get("server"),
                        )
                    else:
                        logger.info(
                            "  New code extracted: %s [%s] "
                            "(authority=%s)",
                            code_str, winner.get("server"),
                            winner_authority,
                        )
                elif result["provenance_recorded"]:
                    # Existing canonical row preserved; new observation
                    # recorded as provenance — the canonical row keeps
                    # its higher-authority expiry / reward / source_url.
                    logger.info(
                        "  Code %s [%s] already canonicalised; "
                        "observation recorded as provenance "
                        "(authority=%s, source_post=%s)",
                        code_str, winner.get("server"),
                        winner_authority, winner_post_id,
                    )
                else:
                    logger.debug(
                        "  Duplicate code skipped: %s [%s]",
                        code_str, winner.get("server"),
                    )

            # Build the set of WINNER OBSERVATION identities to skip.
            # Each canonical winner is uniquely identified by
            # ``(code, server, post_id)`` — the (code, server) pair
            # identifies the canonical row, and the post_id identifies
            # WHICH observation became that canonical row.
            #
            # Round-3 fix: the skip key MUST include the post_id. A
            # single post can win one code and lose another (e.g. a
            # Bahamut post observing ``ONLYBH`` and ``SHARED`` while a
            # Facebook post only observes ``SHARED``). Globally
            # skipping the Bahamut post_id because it won ``ONLYBH``
            # would erase the Bahamut provenance for ``SHARED``,
            # defeating the multi-source evidence guarantee.
            winner_obs_identities = {
                (
                    normalize_code(w.get("code") or ""),
                    normalize_server(w.get("server") or ""),
                    w.get("post_id", "") or "",
                )
                for w in cycle_winners
            }
            for obs in observations:
                obs_post_id = obs.get("post_id", "")
                if not obs_post_id:
                    continue
                code_n = normalize_code(obs.get("code") or "")
                server_n = normalize_server(obs.get("server") or "")
                if not code_n or not server_n:
                    continue
                # Round-3 fix: skip only when THIS observation IS the
                # canonical winner for its identity. Other losers for
                # the same identity (or losers from this post_id for a
                # different code) must still be recorded.
                if (code_n, server_n, obs_post_id) in winner_obs_identities:
                    # The canonical row already represents this exact
                    # observation — skip the duplicate write.
                    continue
                # The canonical row already exists from the winner
                # insert path above (winner IS the first observation
                # for that bucket in this cycle, or a prior cycle).
                # The loser just adds a provenance row.
                code_id = db.get_code_id_by_canonical_identity(
                    code_n, server_n,
                )
                if code_id is None:
                    # No canonical row exists — this can only happen
                    # if the winner insert silently failed. Skip
                    # rather than try to insert a fresh row, since
                    # the loser's lower-authority fields would
                    # otherwise overwrite a future winner.
                    continue
                obs_authority = (
                    obs.get("source_authority")
                    or post_context.get(obs_post_id, {}).get(
                        "source_authority"
                    )
                    or authority_for_platform("")
                )
                recorded = db.record_code_provenance(
                    code_id,
                    source_authority=obs_authority,
                    post_id=obs_post_id,
                    post_url=obs.get("source_url") or "",
                )
                if recorded:
                    logger.info(
                        "  Code %s [%s] loser observation recorded "
                        "as provenance (authority=%s, source_post=%s)",
                        code_n, server_n,
                        obs_authority, obs_post_id,
                    )

            # t_7ba66bcd: Persist the Bahamut parser-handled completion
            # markers AFTER the insert + provenance loop has committed
            # every canonical row. The previous code path persisted the
            # markers inside ``LLMFineFilter.extract_codes()`` via a
            # local ``parser_handled_ids`` set that was never written to
            # the DB — production run-120 to run-123 each reselected the
            # same 57 split-section posts and re-extracted the same 951
            # rows every cycle. Doing it here, after the insert commits,
            # is the right contract:
            #
            #   * A crash before the insert finishes → no marker is
            #     written; the next cycle reselects the post and re-runs
            #     the deterministic parser (regression-safe).
            #   * A crash after the insert finishes but before the marker
            #     is written → the extracted_codes / provenance rows
            #     already exist; the next cycle reselects the post, the
            #     parser emits the same rows, ``extracted_codes``'s
            #     UNIQUE(code, server) index dedups them, and the only
            #     visible cost is a wasted parser pass (no data loss,
            #     no duplicate publishes).
            #   * A clean insert + marker write → the next cycle's
            #     resume query skips the post, exactly the contract
            #     ``get_coarse_passed_unprocessed`` was designed for.
            #
            # The marker is written per-post so a partial insert (some
            # posts committed, some failed) still records markers only
            # for the posts whose rows actually landed. We use a
            # per-post try/except so a single DB hiccup doesn't abort
            # the whole batch; the cycle log surfaces any failure.
            marked = 0
            for post_id in bahamut_parser_ids:
                try:
                    db.mark_parser_handled(post_id, "bahamut")
                    marked += 1
                except Exception as exc:  # noqa: BLE001 — observability, never fatal
                    logger.warning(
                        "t_7ba66bcd: mark_parser_handled failed for "
                        "Bahamut post_id=%s: %s; the next cycle will "
                        "re-run the deterministic parser (regression-safe, "
                        "no data loss)",
                        post_id, exc,
                    )
            if marked:
                metrics["bahamut_parser_markers_written"] = marked
                logger.info(
                    "t_7ba66bcd: persisted parser-handled marker for "
                    "%d Bahamut post(s) AFTER insert; next cycle's resume "
                    "query will skip them",
                    marked,
                )

            # t_cdaf93c5 B1: persist Wikiru / Fandom / Pocket Tactics /
            # Facebook parser-handled markers in the same AFTER-insert
            # block as the Bahamut markers above. The dispatch loop
            # collected ``(post_id, parser_label)`` intents without
            # committing any marker — only now, after every canonical
            # winner insert + provenance write for the cycle has
            # committed, do we record the marker rows. A fault in any
            # prior persistence step leaves the marker count at 0 for
            # that post, so the next cycle reselects the post and the
            # parser / UNIQUE(code, server) index guard the dedup.
            parser_markers_written = 0
            for post_id, parser_label in parser_marker_intents:
                if not post_id:
                    continue
                try:
                    db.mark_parser_handled(post_id, parser_label)
                    parser_markers_written += 1
                except Exception as exc:  # noqa: BLE001 — observability, never fatal
                    logger.warning(
                        "t_cdaf93c5 B1: mark_parser_handled failed for "
                        "%s post_id=%s: %s; the next cycle will re-run "
                        "the deterministic parser (regression-safe, "
                        "no data loss)",
                        parser_label, post_id, exc,
                    )
            if parser_markers_written:
                metrics["parser_markers_written"] = (
                    metrics.get("parser_markers_written", 0)
                    + parser_markers_written
                )
                logger.info(
                    "t_cdaf93c5 B1: persisted parser-handled marker for "
                    "%d Wikiru/Fandom/PocketTactics/Facebook post(s) "
                    "AFTER insert + provenance; next cycle's resume "
                    "query will skip them",
                    parser_markers_written,
                )

            # ── Step 6: Expire old codes ──────────────────────────────────────
            db.mark_expired_codes()

            # ── Step 7: Publish new codes ──────────────────────────────────────
            # Per t_ff9c5090 Fix A: one cross-server composite post per cycle.
            # All unpublished codes from all servers go into a single
            # format_cross_server_composite_post() call. Each server gets a
            # named section ([TW], [JP], [GL]). If the combined post exceeds
            # 300 graphemes, trailing codes are dropped (fail-closed — they
            # stay unpublished this cycle and can retry next cycle).
            #
            # Fallback (cross-server None): route through the per-server
            # composite builder so single-path semantics are preserved
            # (the single path only applies when composite doesn't work).
            #
            # t_00632196 R2: when resume Layer 3 already attempted publication
            # and overflowed in this cycle (resume_deferred_ids is non-empty),
            # Step 7 is SKIPPED entirely. The "one publish_batch per
            # run_cycle" invariant requires exactly one publish_batch when
            # resume had overflow. Same-cycle new codes (Step 5 inserts) stay
            # unpublished and are picked up by resume as backlog next cycle,
            # where they can be batched together with the previous overflow
            # leftovers. This produces fewer, denser posts at the cost of one
            # cycle of latency for the new code.
            unpublished = db.get_unpublished_codes()
            if resume_deferred_ids:
                deferred_new_codes = [e for e in unpublished if e["id"] not in resume_deferred_ids]
                logger.info(
                    "Step 7: SKIPPED — resume overflowed %d code(s) in this "
                    "cycle (resume_deferred_ids=%s); deferring %d same-cycle "
                    "new code(s) (post_ids=%s) to next cycle for unified "
                    "batch. publish_batch NOT called from Step 7.",
                    len(resume_deferred_ids),
                    sorted(resume_deferred_ids),
                    len(deferred_new_codes),
                    [e["post_id"] for e in deferred_new_codes],
                )
                metrics["step7_skipped_due_to_resume_overflow"] = len(resume_deferred_ids)
                metrics["step7_deferred_same_cycle_new_codes"] = len(deferred_new_codes)
                # t_00632196 R2: Step 7 itself emits no batch, so don't
                # touch published_batches / published_singles (they may have
                # been set by Step 7's own logic in a normal cycle, but here
                # the elif branch is skipped so they're absent). DO NOT
                # overwrite metrics["published_count"] either — Layer 3
                # (resume) already incremented it for the resume partial
                # batch. Overwriting to 0 would erase the resume publish
                # from the cycle's record.
                metrics.setdefault("published_batches", 0)
                metrics.setdefault("published_singles", 0)
                # published_skipped is the count of codes left unpublished
                # by resume overflow (will retry next cycle). Step 7
                # itself doesn't skip anything in this path.
                metrics["published_skipped"] = len(resume_deferred_ids)
            elif unpublished:
                # Try cross-server composite first — one post total.
                cross_text, cross_kept, cross_per_server = format_cross_server_composite_post(
                    unpublished,
                    hashtag_set_index=0,
                )
                # t_84651e28 Blocker 2: initialize both paths' deferred counters
                cross_omitted: list[dict] = []
                skipped: list[dict] = []
                batch_payloads: list[tuple[list[int], str]] = []
                single_payloads: list[tuple[int, str]] = []
                if cross_text is not None and cross_kept:
                    # One post for the whole cycle. Build the batch_payload
                    # as a single-entry list so publish_batch handles it.
                    all_kept_ids = [e["id"] for e in cross_kept]
                    batch_payloads = [(all_kept_ids, cross_text)]
                    # t_84651e28: compute omitted entries that were dropped by
                    # the formatter due to 300-grapheme limit. These stay
                    # unpublished and are observable via metrics/log.
                    cross_omitted = [e for e in unpublished if e["id"] not in all_kept_ids]
                    omitted_by_server: dict[str, int] = {}
                    for e in cross_omitted:
                        srv = e.get("server", "UNKNOWN")
                        omitted_by_server[srv] = omitted_by_server.get(srv, 0) + 1
                    logger.info(
                        "Published cross-server composite covering %d codes (servers: %s)",
                        len(cross_kept), list(cross_per_server.keys()),
                    )
                    if cross_omitted:
                        logger.warning(
                            "Publish: %d code(s) omitted due to 300-grapheme limit "
                            "(per-server breakdown: %s); left unpublished this cycle",
                            len(cross_omitted), omitted_by_server,
                        )
                else:
                    # Cross-server didn't fit at all. Per t_ceabcaf6 the
                    # Step 7 fallback MUST NOT route single codes through
                    # ``format_bluesky_post`` (legacy single-code product
                    # format). Instead, try the compact path per-server:
                    # group the unpublished list by server and run the
                    # SAME compact formatter on each group. Single-code
                    # groups therefore still emit the v1.0 compact
                    # skeleton (not the legacy format_bluesky_post output).
                    # If even a per-server compact cannot fit (e.g. a
                    # single 250-char code that exceeds the budget by
                    # itself), the codes are left unpublished this cycle
                    # — same fail-closed semantics as the cross-server
                    # path. The historical ``_build_publish_payloads``
                    # helper remains defined for callers outside Step 7
                    # (and for the ``TestBuildPublishPayloads*`` tests
                    # that drive it directly), but Step 7's main path no
                    # longer calls it.
                    by_server_local: dict[str, list[dict]] = {}
                    for e in unpublished:
                        srv = str(e.get("server", "")).upper() or "UNKNOWN"
                        by_server_local.setdefault(srv, []).append(e)
                    for srv_key, server_entries in by_server_local.items():
                        srv_text, srv_kept, _ps = format_cross_server_composite_post(
                            server_entries,
                        )
                        if srv_text is None or not srv_kept:
                            for e in server_entries:
                                skipped.append({
                                    "id": e.get("id"),
                                    "code": e.get("code"),
                                    "server": srv_key,
                                    "reason": "compact_formatter_rejected_in_fallback",
                                })
                            continue
                        srv_ids = [e["id"] for e in srv_kept]
                        # t_48e7cfc0 W2: when the per-server compact formatter
                        # trims some entries to fit the 300-grapheme budget,
                        # those entries are NOT in srv_kept. The previous code
                        # silently dropped them, which broke observability on
                        # the fallback path. Surface them as structured
                        # skipped entries (with the same fail-closed semantics
                        # as the cross-server omitted path), so metrics/log
                        # accurately count and explain the deferral.
                        srv_kept_id_set = set(srv_ids)
                        fallback_omitted = [
                            e for e in server_entries
                            if e["id"] not in srv_kept_id_set
                        ]
                        for e in fallback_omitted:
                            skipped.append({
                                "id": e.get("id"),
                                "code": e.get("code"),
                                "server": srv_key,
                                "reason": "compact_fallback_omitted_due_to_300_graphemes",
                            })
                        batch_payloads.append((srv_ids, srv_text))
                    if skipped:
                        # Aggregate reasons for the operator warning. The
                        # compact-fallback path may now include both
                        # "compact_formatter_rejected_in_fallback" (formatter
                        # returned None) and
                        # "compact_fallback_omitted_due_to_300_graphemes"
                        # (formatter returned a partial set) — surface both
                        # in the breakdown so on-call engineers can tell
                        # which mechanism dropped the codes.
                        reason_breakdown: dict[str, int] = {}
                        for entry in skipped:
                            r = entry.get("reason", "unknown")
                            reason_breakdown[r] = reason_breakdown.get(r, 0) + 1
                        logger.warning(
                            "Publish: %d code(s) omitted in compact-fallback "
                            "(reason breakdown: %s); left unpublished this cycle",
                            len(skipped),
                            reason_breakdown,
                        )
                published_batches = 0
                if batch_payloads:
                    published_batches = self.publisher.publish_batch(batch_payloads)
                    logger.info(
                        "Published %d composite batch(es) covering %d codes",
                        published_batches,
                        sum(len(ids) for ids, _ in batch_payloads),
                    )
                published_singles = 0
                if single_payloads:
                    published_singles = self.publisher.publish_new_codes(single_payloads)
                    logger.info(
                        "Published %d/%d single-code posts",
                        published_singles, len(single_payloads),
                    )
                published_count = published_batches + published_singles
                metrics["published_count"] = published_count
                metrics["published_batches"] = published_batches
                metrics["published_singles"] = published_singles
                # t_84651e28: published_skipped = omitted (cross-server) or formatter-skipped (per-server)
                metrics["published_skipped"] = len(cross_omitted) or len(skipped)
            else:
                # t_f8b16b11 F1: "No unpublished codes" alone is too quiet
                # for the operator when the LLM just inserted codes that
                # turned out to be all-expired (e.g. 5/25 expiry_hint
                # resolved to 2026-05-25, today is 2026-06-01). The
                # breakdown helper shows publishable / expired /
                # dedup_suppressed / already_published / total so a
                # human can tell at a glance whether the empty queue
                # is expected (everything published/expired) or
                # suspicious (newly inserted codes missing from queue).
                logger.info("No unpublished codes to publish.")
                _log_publishable_queue_breakdown(unpublished, logger)

            # ── Step 8: Update checkpoints only after ALL collectors succeeded ──
            # Per spec §5.3: "本輪 collector 完整成功後才更新 checkpoint"
            # t_80117418: 5 條來源（Twitter / Facebook / Bahamut / Wikiru /
            # Fandom）一併推進，由 ``_update_checkpoints`` 內的
            # ``decide_checkpoint_actions`` 走 5-tuple 判定哪些該 save。
            # t_e99d6284: 6 條來源 — 帶上 pockettactics_update。
            self._update_checkpoints(
                twitter_checkpoint_update,
                facebook_checkpoint_update,
                bahamut_checkpoint_update,
                wikiru_update=wikiru_checkpoint_update,
                fandom_update=fandom_checkpoint_update,
                pockettactics_update=pockettactics_checkpoint_update,
            )

        except Exception as exc:
            error_msg = f"{type(exc).__name__}: {exc}"
            logger.exception("Cycle failed: %s", exc)

        finally:
            # ── Step 9: Finish pipeline run (always) ──────────────────────────
            # P1-D: source_unavailable is now a structured, machine-readable
            # comma-separated tag list (e.g. "twitter_source_unavailable,
            # bahamut_source_unavailable"). The human-readable summary
            # stays in ``error`` so on-call engineers can still read the
            # failure mode at a glance. Source-only failures (with fallback
            # OK) are recorded as source_unavailable but do NOT flip
            # pipeline status to "failed" (P1-C fallback-aware health).
            unique_sources = list(dict.fromkeys(self._source_unavailable))
            # P3-A: server_health_fail 判定改呼叫 main_policy.has_server_health_fail。
            # 行為等價於原 `any(s in unique_sources for s in ("nitter_and...",
            # "facebook_and..."))`，但 tag 集中於 main_policy 模組，方便後續審計。
            server_health_fail = has_server_health_fail(unique_sources)
            # P1-D: keep the human-readable summary in ``error`` for any
            # source failure — single source outages are not fatal but
            # MUST be visible. Idempotent so re-entry can't double-append.
            for tag in unique_sources:
                if not error_msg or tag not in error_msg:
                    error_msg = (error_msg + "; " if error_msg else "") + tag
            if server_health_fail and (not error_msg or TAG_SERVER_HEALTH_FAIL not in error_msg):
                error_msg = (error_msg + "; " if error_msg else "") + TAG_SERVER_HEALTH_FAIL
            # P1-A: 3-consecutive all-LLM-fail cycles trigger a one-shot
            # alarm. The streak counter lives in app_settings so it
            # survives container restarts; a single LLM success resets
            # it. The alarm only flips pipeline status to "failed" on
            # the cycle that crosses the threshold — subsequent
            # all-fail cycles keep the alarm on but don't keep flipping
            # status (the smoke script would get spammed otherwise).
            try:
                llm_streak, llm_should_alarm = _update_llm_fail_streak(
                    cycle_llm_attempted, cycle_llm_succeeded
                )
            except Exception as streak_exc:
                logger.warning("LLM fail streak update failed (non-fatal): %s", streak_exc)
                llm_streak, llm_should_alarm = 0, False
            if llm_should_alarm:
                logger.error(
                    "P1-A alarm: LLM has failed for %d consecutive cycles "
                    "(threshold=%d). Recording llm_fail_count=%d and flipping "
                    "pipeline status to 'failed'.",
                    llm_streak, getattr(config, "LLM_FAIL_ALARM_THRESHOLD", 3), llm_streak,
                )
                if not error_msg or f"llm_fail_count={llm_streak}" not in error_msg:
                    error_msg = (error_msg + "; " if error_msg else "") + f"llm_fail_count={llm_streak}"
            # P1-C: status='failed' ONLY for fatal conditions:
            #   * server_health_fail  — both upstream and Bahamut
            #     fallback are unavailable
            #   * llm_should_alarm    — 3 consecutive all-LLM-fail cycles
            #     (P1-A)
            #   * llm_extraction_failed (F2 contract) — any LLM batch
            #     loss makes the cycle's primary extraction objective
            #     incomplete; the status must reflect that. This
            #     preserves the F2 test_f2_fail_closed contract.
            # Single source_unavailable alone (e.g. Facebook with
            # Bahamut OK) is NOT fatal — status stays 'done'.
            llm_extraction_failed = bool(error_msg) and (
                "llm_extraction_failed" in error_msg
            )
            # P3-A: 將 pipeline_failed 判定改呼叫 main_policy helper。
            pipeline_failed = should_pipeline_status_fail(
                server_health_fail, llm_should_alarm, llm_extraction_failed,
            )
            # P1-D: write the source_unavailable list to the dedicated
            # column. error remains the human-readable summary.
            db.finish_pipeline_run(
                run_id,
                "failed" if pipeline_failed else "done",
                metrics,
                error_msg,
                source_unavailable=",".join(unique_sources) if unique_sources else None,
            )
            # ── Step 10: Raw data cleanup (always, even on failure) ────────────
            try:
                cleanup_stats = db.cleanup_raw_data()
                if cleanup_stats["raw_json_cleared"] or cleanup_stats["llm_attempts_cleared"]:
                    logger.info(
                        "Cleanup: raw_json cleared=%d, llm_attempts cleared=%d",
                        cleanup_stats["raw_json_cleared"],
                        cleanup_stats["llm_attempts_cleared"],
                    )
            except Exception as cleanup_exc:
                logger.warning("cleanup_raw_data() failed (non-fatal): %s", cleanup_exc)
            logger.info("=== Cycle complete (run_id=%d, error=%s) ===", run_id, error_msg)
            # Fail-closed: return False if any error was recorded. P1-C
            # changed the meaning of "fatal" — only server_health_fail and
            # the 3-cycle LLM alarm flip pipeline status to "failed", but
            # smoke still needs to alert on any visible error (single
            # source outage, etc.). The error_msg column is the single
            # source of truth for "did anything go wrong this cycle".
            return error_msg is None

    # ── Checkpoint helpers ─────────────────────────────────────────────────────

    def _load_twitter_checkpoint(self) -> dict | None:
        """Load Twitter/Nitter checkpoints keyed by server (GL/JP)."""
        result = {}
        for server in ("GL", "JP"):
            cp = db.get_checkpoint("nitter", f"@Reverse1999_{server}", server)
            if cp:
                result[server] = {
                    "last_seen_tweet_id": cp.get("cursor_value") or cp.get("last_seen_post_id") or "",
                    "last_seen_created_at": cp.get("last_seen_created_at") or "",
                    "last_seen_text_snippet": cp.get("last_seen_text_snippet") or "",
                }
        return result if result else None

    def _load_facebook_checkpoint(self) -> dict | None:
        """Load Facebook checkpoint from SQLite. Returns dict or None."""
        cp = db.get_checkpoint("facebook", config.FACEBOOK_ACCOUNT_LABEL, "TW")
        if not cp:
            return None
        return {
            "last_seen_guid": cp.get("cursor_value") or "",
            "last_seen_created_at": cp.get("last_seen_created_at") or "",
            "last_seen_text_snippet": cp.get("last_seen_text_snippet") or "",
            "last_seen_url": cp.get("last_seen_url") or None,
        }

    def _load_bahamut_checkpoint(self) -> dict | None:
        """Load Bahamut checkpoint from SQLite. Returns dict keyed by server or None.

        Round-3 fix: distinguish a present-but-invalid ``cursor_json`` from
        an absent one. Truncated JSON, non-dict top-level, and other
        malformed shapes are NOT silently reinterpreted as a legacy
        checkpoint (that path let a corrupted row erase the strict-decoded
        baseline identity, then the next cycle re-emitted the snapshot
        as ``new``). When ``cursor_json`` is present-but-invalid we
        surface a corruption marker on the returned dict and leave the
        stored bytes unchanged; ``_collect_bahamut`` flips
        ``_bahamut_ok`` to False so the cycle fails closed without
        advancing the checkpoint or growing the downstream tables.

        The legacy ``cursor_value`` alias still maps to
        ``last_seen_text_sha256`` for genuinely-old checkpoints whose
        ``cursor_json`` is empty (the one-time validated semantic
        migration path).
        """
        cp = db.get_checkpoint("bahamut", "TW", "TW")
        if not cp:
            return None
        cursor_json = cp.get("cursor_json")
        import json

        # Round-3: present-but-invalid cursor_json is a source failure.
        # A truly-absent cursor_json (``None`` / ``""``) is the legacy
        # fresh-DB migration branch and stays untouched.
        if cursor_json:
            try:
                decoded = json.loads(cursor_json)
            except (TypeError, ValueError) as exc:
                return {
                    "_bahamut_cursor_corrupted": True,
                    "_bahamut_cursor_reason": (
                        "cursor_json_truncated_or_invalid_json"
                    ),
                    "_bahamut_cursor_error": str(exc),
                }
            if not isinstance(decoded, dict):
                return {
                    "_bahamut_cursor_corrupted": True,
                    "_bahamut_cursor_reason": (
                        "cursor_json_top_level_not_dict:"
                        f"{type(decoded).__name__}"
                    ),
                }
            cursor: dict = decoded
        else:
            cursor = {}
        # Preserve legacy rows without rewriting them. Older checkpoints may
        # hold only cursor_value/raw hash and no JSON semantic field; exposing
        # that value as last_seen_text_sha256 lets the collector perform the
        # one-time validated semantic-baseline migration.
        if not cursor.get("last_seen_text_sha256") and cp.get("cursor_value"):
            cursor["last_seen_text_sha256"] = cp["cursor_value"]
        for source_key, target_key in (
            ("last_seen_created_at", "last_seen_created_at"),
            ("last_seen_text_snippet", "last_seen_text_snippet"),
        ):
            if not cursor.get(target_key) and cp.get(source_key):
                cursor[target_key] = cp[source_key]
        return cursor or None

    def _has_bahamut_semantic_checkpoint(self) -> bool:
        """Return True iff a Bahamut checkpoint row exists that already
        carries a semantic (provider-independent) hash.

        ``_load_bahamut_checkpoint`` is permissive: it surfaces the legacy
        raw-hash value via the ``last_seen_text_sha256`` alias so the
        collector can perform the one-time semantic migration. That alias
        would otherwise confuse cold-start suppression, which must only
        fire on truly fresh DBs. A checkpoint row whose ``cursor_json``
        already carries ``last_seen_code_payload_sha256`` is the
        post-migration shape; a row whose ``cursor_value`` is set but
        whose JSON envelope is empty is the legacy shape we must
        migrate through the formal collector path.
        """
        cp = db.get_checkpoint("bahamut", "TW", "TW")
        if not cp:
            return False
        cursor_json = cp.get("cursor_json")
        if not cursor_json:
            return False
        import json
        try:
            decoded = json.loads(cursor_json)
        except (TypeError, ValueError):
            return False
        return bool(
            isinstance(decoded, dict)
            and decoded.get("last_seen_code_payload_sha256")
        )

    def _save_twitter_checkpoint(self, update: dict):
        """Save Twitter/Nitter checkpoint updates for each server."""
        for server, data in update.items():
            account = f"@Reverse1999_{server}"
            db.upsert_checkpoint(
                source="nitter",
                account=account,
                server=server,
                cursor_type="tweet_id",
                cursor_value=data.get("last_seen_tweet_id", ""),
                last_seen_post_id=data.get("last_seen_tweet_id"),
                last_seen_created_at=data.get("last_seen_created_at"),
                last_seen_text_snippet=data.get("last_seen_text_snippet"),
            )

    def _save_bahamut_checkpoint(self, update: dict):
        """Save Bahamut first-floor content-hash checkpoint."""
        import json
        cursor_json = json.dumps(update, ensure_ascii=False)
        cursor_value = update.get("last_seen_code_payload_sha256") or update.get("last_seen_text_sha256", "")
        db.upsert_checkpoint(
            source="bahamut",
            account="TW",
            server="TW",
            cursor_type="content_hash",
            cursor_value=cursor_value,
            cursor_json=cursor_json,
            last_seen_created_at=update.get("last_seen_created_at"),
            last_seen_text_snippet=update.get("last_seen_text_snippet"),
        )

    def _save_facebook_checkpoint(self, update: dict):
        """Save Facebook guid-based checkpoint."""
        db.upsert_checkpoint(
            source="facebook",
            account=config.FACEBOOK_ACCOUNT_LABEL,
            server="TW",
            cursor_type="guid",
            cursor_value=update.get("last_seen_guid", ""),
            last_seen_created_at=update.get("last_seen_created_at", ""),
            last_seen_text_snippet=update.get("last_seen_text_snippet", ""),
        )

    # ── t_80117418: Wikiru / Fandom checkpoint helpers (兩條「補充來源」) ────────
    # Wikiru JP 與 Fandom GL 兩條 wiki / promo page 來源為主流程的補
    # 充資料源，cursor 採 content-hash 形式（與 Bahamut 同形），但
    # server 分別為 JP / GL（與 Nitter 對應 server 一致）。Checkpoint
    # 推進判定邏輯與 Nitter / Facebook / Bahamut 同形：來源 OK 且
    # update non-None → save。

    def _load_wikiru_checkpoint(self) -> dict | None:
        """Load Wikiru JP content-hash checkpoint from SQLite.

        Returns dict with ``last_seen_code_payload_sha256`` (the new
        Phase 2 / t_2885a60d emit gate — canonical parser-row-set
        hash), ``last_seen_text_sha256`` (raw-HTML parent sha, kept
        as a raw-observability / migration alias), plus
        ``last_seen_url`` / ``last_seen_text_snippet`` (matching
        ``WikiruCollector.fetch_recent_posts``'s update contract),
        or ``None`` if the row does not exist.

        t_2885a60d — the emit gate now prefers
        ``last_seen_code_payload_sha256`` (canonical parser row set)
        over ``last_seen_text_sha256`` (raw HTML) so non-code-area
        noise does not trigger re-emission. The legacy key is still
        loaded into the dict because the collector uses it as a
        one-time migration path: on the first read, a checkpoint
        that ONLY has the legacy key is matched against the raw
        parent sha and suppressed.
        """
        cp = db.get_checkpoint("wikiru", "Wikiru_JP", "JP")
        if not cp:
            return None
        cursor_json_str = cp.get("cursor_json") or ""
        # cursor_json may be the JSON dump of the previous cycle's
        # ``checkpoint_update`` dict, OR a plain URL string (older
        # code paths stored the bare URL there). Decode JSON when
        # it parses cleanly; otherwise fall through to the legacy
        # URL-only path.
        decoded: dict = {}
        if cursor_json_str:
            try:
                import json as _json
                parsed = _json.loads(cursor_json_str)
                if isinstance(parsed, dict):
                    decoded = parsed
            except (ValueError, TypeError):
                decoded = {}
        # Emit gate first; fall back to cursor_value (which the
        # legacy save path also wrote with the raw parent sha) and
        # then to the decoded cursor_json's last_seen_text_sha256.
        code_payload_sha = (
            decoded.get("last_seen_code_payload_sha256")
            or ""
        )
        text_sha = (
            decoded.get("last_seen_text_sha256")
            or cp.get("cursor_value")
            or ""
        )
        url = (
            decoded.get("last_seen_url")
            or (cursor_json_str if not decoded else "")
            or ""
        )
        snippet = (
            decoded.get("last_seen_text_snippet")
            or cp.get("last_seen_text_snippet")
            or ""
        )
        out: dict = {
            "last_seen_code_payload_sha256": code_payload_sha,
            "last_seen_text_sha256": text_sha,
            "last_seen_url": url,
            "last_seen_text_snippet": snippet,
        }
        # Strip empty keys so the collector's ``checkpoint.get(...)``
        # returns ``None`` on a legacy checkpoint that did not have
        # the new field — that's how it knows to fall back to the
        # legacy ``last_seen_text_sha256`` match.
        return {k: v for k, v in out.items() if v}

    def _save_wikiru_checkpoint(self, update: dict | None):
        """Save Wikiru JP content-hash checkpoint.

        Stores the full ``last_seen_*`` payload in ``cursor_json`` so
        the next cycle's collector can compare content hashes via
        ``WikiruCollector.fetch_recent_posts(checkpoint)``.

        t_2885a60d — ``cursor_value`` (the indexed column the
        decision / observability layer compares) now holds the
        **canonical parser-row-set sha** (``last_seen_code_payload_sha256``)
        instead of the raw-HTML parent sha. The raw-HTML parent sha
        still ships in ``cursor_json`` as ``last_seen_text_sha256``
        so a legacy read path that expects it finds it. The full
        ``update`` dict is JSON-dumped into ``cursor_json`` so the
        load helper can rebuild every field without ambiguity.

        ``update`` is typed as ``dict | None`` to match the broader
        ``_save_*_checkpoint`` contract (callers in
        ``_update_checkpoints`` always pre-check ``should_save=True``,
        so the None branch is just a defensive no-op).
        """
        if not update:
            return
        import json
        # Phase 2 / t_2885a60d: cursor_value is now the canonical
        # code-payload sha — the SAME key the collector uses for
        # emit gating. The raw parent sha stays in cursor_json as a
        # raw-observability / migration alias.
        cursor_value = update.get("last_seen_code_payload_sha256", "")
        if not cursor_value:
            # Defensive: a caller that somehow hands us an update
            # without the new key falls back to the legacy raw-sha
            # so we don't accidentally write an empty cursor_value.
            cursor_value = update.get("last_seen_text_sha256", "")
        cursor_json = json.dumps(update, ensure_ascii=False)
        db.upsert_checkpoint(
            source="wikiru",
            account="Wikiru_JP",
            server="JP",
            cursor_type="content_hash",
            cursor_value=cursor_value,
            cursor_json=cursor_json,
            last_seen_created_at=update.get("last_seen_created_at"),
            last_seen_text_snippet=update.get("last_seen_text_snippet"),
        )
    def _load_fandom_checkpoint(self) -> dict | None:
        """Load Fandom GL content-hash checkpoint from SQLite.

        t_2885a60d — symmetric to ``_load_wikiru_checkpoint``:
        returns the canonical payload sha (the new emit gate),
        the raw parent sha (kept as observability / migration
        alias), plus ``last_seen_url`` / ``last_seen_text_snippet``
        matching ``FandomCollector.fetch_recent_posts``'s update
        contract, or ``None`` if the row does not exist.
        """
        cp = db.get_checkpoint("fandom", "Fandom_GL", "GL")
        if not cp:
            return None
        cursor_json_str = cp.get("cursor_json") or ""
        decoded: dict = {}
        if cursor_json_str:
            try:
                import json as _json
                parsed = _json.loads(cursor_json_str)
                if isinstance(parsed, dict):
                    decoded = parsed
            except (ValueError, TypeError):
                decoded = {}
        code_payload_sha = (
            decoded.get("last_seen_code_payload_sha256")
            or ""
        )
        text_sha = (
            decoded.get("last_seen_text_sha256")
            or cp.get("cursor_value")
            or ""
        )
        url = (
            decoded.get("last_seen_url")
            or (cursor_json_str if not decoded else "")
            or ""
        )
        snippet = (
            decoded.get("last_seen_text_snippet")
            or cp.get("last_seen_text_snippet")
            or ""
        )
        out: dict = {
            "last_seen_code_payload_sha256": code_payload_sha,
            "last_seen_text_sha256": text_sha,
            "last_seen_url": url,
            "last_seen_text_snippet": snippet,
        }
        return {k: v for k, v in out.items() if v}

    def _save_fandom_checkpoint(self, update: dict | None):
        """Save Fandom GL content-hash checkpoint.

        Same shape as ``_save_wikiru_checkpoint`` (Wikiru / Fandom
        are both content-hash cursors with the same last_seen_*
        fields). t_2885a60d — ``cursor_value`` now carries the
        canonical active-row-payload sha, not the raw-API/desktop
        parent sha. The raw parent sha is still embedded in
        ``cursor_json`` as ``last_seen_text_sha256``.

        ``update`` is typed as ``dict | None`` to match the broader
        ``_save_*_checkpoint`` contract; the None branch is a
        defensive no-op (callers pre-check ``should_save=True``).
        """
        if not update:
            return
        import json
        cursor_value = update.get("last_seen_code_payload_sha256", "")
        if not cursor_value:
            cursor_value = update.get("last_seen_text_sha256", "")
        cursor_json = json.dumps(update, ensure_ascii=False)
        db.upsert_checkpoint(
            source="fandom",
            account="Fandom_GL",
            server="GL",
            cursor_type="content_hash",
            cursor_value=cursor_value,
            cursor_json=cursor_json,
            last_seen_created_at=update.get("last_seen_created_at"),
            last_seen_text_snippet=update.get("last_seen_text_snippet"),
        )

    # ── Pocket Tactics checkpoint helpers (t_e99d6284) ─────────────────────

    def _load_pockettactics_checkpoint(self) -> dict | None:
        """Load Pocket Tactics GL checkpoint.

        Pocket Tactics uses the same ``content_hash`` cursor type as
        Wikiru / Fandom; the freshness evidence is stored as
        ``last_seen_article_modified_time`` inside ``cursor_json`` and
        is consumed by ``PocketTacticsCollector._checkpoint_freshness``.
        """
        cp = db.get_checkpoint("pockettactics", "PocketTactics", "GL")
        if cp is None:
            return None
        import json as _json
        cursor_json = cp.get("cursor_json") or ""
        try:
            inner = _json.loads(cursor_json) if cursor_json else {}
        except Exception:
            inner = {}
        # Flatten the cursor_json into the public checkpoint shape so
        # callers don't need to know about the storage layer's
        # nested format.
        out = dict(inner)
        if "last_seen_text_sha256" not in out and cp.get("cursor_value"):
            out["last_seen_text_sha256"] = cp["cursor_value"]
        return out

    def _save_pockettactics_checkpoint(self, update: dict | None):
        """Save Pocket Tactics GL content-hash + freshness checkpoint.

        ``cursor_value`` is the page body sha (acts as the same
        ``content_hash`` cursor type that Wikiru / Fandom use so the
        storage layer's index layout stays symmetric). The full
        update payload (including the freshness evidence
        ``last_seen_article_modified_time``) is preserved in
        ``cursor_json`` so ``_load_pockettactics_checkpoint`` can
        recover it on the next cycle.

        ``update`` is typed as ``dict | None`` for symmetry with the
        other ``_save_*_checkpoint`` helpers; the None branch is a
        defensive no-op (callers pre-check ``should_save=True``).
        """
        if not update:
            return
        import json
        cursor_value = update.get("last_seen_text_sha256", "")
        cursor_json = json.dumps(update, ensure_ascii=False)
        # t_a212d9d6: the checkpoint row must carry the synthetic post
        # id (``f"pt_{body_sha[:16]}"`` from the collector). The
        # collector payload does not echo the post id (the id is
        # derived from the body sha that already lives in
        # ``cursor_value``), so we reconstruct it deterministically
        # here for audit-friendliness.
        synthetic_post_id = ""
        if cursor_value:
            synthetic_post_id = f"pt_{cursor_value[:16]}"
        db.upsert_checkpoint(
            source="pockettactics",
            account="PocketTactics",
            server="GL",
            cursor_type="content_hash",
            cursor_value=cursor_value,
            cursor_json=cursor_json,
            last_seen_post_id=synthetic_post_id or None,
            last_seen_created_at=update.get("last_seen_article_modified_time"),
            last_seen_text_snippet=update.get("last_seen_text_snippet"),
        )

    def _update_checkpoints(
        self,
        twitter_update: dict | None,
        facebook_update: dict | None,
        bahamut_update: dict | None,
        *,
        wikiru_update: dict | None = None,
        fandom_update: dict | None = None,
        pockettactics_update: dict | None = None,
    ):
        """
        P1-C: per-source independent checkpoint updates.

        Each source advances its own checkpoint based on its own success
        state. A failure in source A no longer blocks source B from
        advancing (audit F2 / D1: "單一來源失敗不得阻斷其他成功來源
        checkpoint"). Source failure is still recorded in
        ``_source_unavailable`` for observability — the caller surfaces it
        via ``pipeline_runs.source_unavailable`` and the human-readable
        ``error`` column.

        Fallback-aware health policy lives one layer up: the
        ``_update_checkpoints`` helper just tracks per-source availability
        and updates what it can. Server-level health fail (only triggered
        when upstream AND Bahamut fallback both fail for a given server)
        is computed by ``run_cycle()`` so the source_unavailable list and
        the ``server_health_fail`` marker stay in one place.

        P3-A 輕量拆分：source_unavailable tag 計算 + checkpoint save
        判定抽到 ``main_policy.compute_source_unavailable_tags`` 與
        ``main_policy.decide_checkpoint_actions``。本方法保留日誌、I/O
        副作用；只把決策邏輯換成 helper 呼叫。行為完全等價（見
        ``tests/test_p3a_main_policy.py`` 與既有 ``test_p1c_d_health_policy``
        端對端回歸）。

        t_e99d6284: 6th source — Pocket Tactics 加入，呼叫
        ``decide_checkpoint_actions`` 與
        ``compute_source_unavailable_tags`` 都帶上
        ``pockettactics_ok`` / ``pockettactics_update``。Wikiru /
        Fandom / Pocket Tactics 三條補充來源都走相同的「非
        upstream+fallback pair」語意 — 失效不升級為 server_health_fail。
        """
        twitter_failed = not self._twitter_ok
        facebook_failed = not self._facebook_ok
        bahamut_failed = not self._bahamut_ok
        # t_80117418: 兩條「補充來源」對應的 failed 旗標。Wikiru /
        # Fandom 失效時，``compute_source_unavailable_tags`` 只
        # 單獨 append ``wikiru_source_unavailable`` /
        # ``fandom_source_unavailable``，不參與 server_health_fail
        # 升級條件。
        wikiru_failed = not self._wikiru_ok
        fandom_failed = not self._fandom_ok
        # t_e99d6284: Pocket Tactics 同樣有 ok 旗標。
        pockettactics_failed = not self._pockettactics_ok

        # P3-A：原 inline 五段 append 改為呼叫 helper。輸出順序、tag 內容、
        # server_health_fail 升級條件均與 P1-C / P1-D 行為完全一致。
        # t_80117418: 兩條補充來源對應的 wikiru_ok / fandom_ok 也帶入
        # helper；helper 內自動決定是否 append Wikiru / Fandom tag。
        # t_e99d6284: 6th source 加入 — pockettactics_ok 一併帶入。
        for tag in compute_source_unavailable_tags(
            self._twitter_ok, self._facebook_ok, self._bahamut_ok,
            wikiru_ok=self._wikiru_ok, fandom_ok=self._fandom_ok,
            pockettactics_ok=self._pockettactics_ok,
        ):
            self._source_unavailable.append(tag)

        # H1: per-server Nitter outage tags. Even when
        # ``_twitter_ok`` is True (i.e. JP returned posts while GL
        # was down), the dashboard should still see exactly which
        # Nitter server degraded. The helper translates the
        # collector's per-server signal into tags. We dedupe-append
        # because the same tag can be present from the
        # ``compute_source_unavailable_tags`` call above in the
        # full-outage case (e.g. both GL and JP down → both
        # per-server tags are valid; the coarse
        # ``twitter_source_unavailable`` is separate).
        for tag in compute_nitter_per_server_unavailable_tags(
            getattr(self, "_twitter_unavailable_servers", None)
        ):
            if tag not in self._source_unavailable:
                self._source_unavailable.append(tag)

        # P3-A：原三段「if not X_failed and X_update is not None」改為
        # iterate over decide_checkpoint_actions() 結果。should_save 條件
        # 與原碼相同 (ok=True AND update is not None)；caller 仍負責
        # save / log。
        # t_80117418: 5 條來源 — Wikiru / Fandom 的 ok 與 update 帶入
        # helper，caller iterate 全部 5 個 tuple 走對應的
        # ``_save_*_checkpoint`` 與 log。
        decisions = decide_checkpoint_actions(
            self._twitter_ok, self._facebook_ok, self._bahamut_ok,
            twitter_update, facebook_update, bahamut_update,
            wikiru_ok=self._wikiru_ok, fandom_ok=self._fandom_ok,
            wikiru_update=wikiru_update, fandom_update=fandom_update,
            # t_e99d6284: 6th source 加入。
            pockettactics_ok=self._pockettactics_ok,
            pockettactics_update=pockettactics_update,
        )
        for source_name, update, should_save in decisions:
            if should_save:
                if source_name == SOURCE_NAME_TWITTER:
                    self._save_twitter_checkpoint(update)
                    logger.info("Twitter/Nitter checkpoint updated: %s", update)
                elif source_name == SOURCE_NAME_FACEBOOK:
                    self._save_facebook_checkpoint(update)
                    logger.info("Facebook checkpoint updated: %s", update)
                elif source_name == SOURCE_NAME_BAHAMUT:
                    self._save_bahamut_checkpoint(update)
                    logger.info(
                        "Bahamut checkpoint updated: %s",
                        _summarize_bahamut_checkpoint(update),
                    )
                elif source_name == SOURCE_NAME_WIKIRU:
                    # t_80117418: Wikiru JP 的 checkpoint 推進。cursor_json
                    # 內含 last_seen_text_sha256 / last_seen_url /
                    # last_seen_text_snippet（per
                    # ``WikiruCollector.fetch_recent_posts`` 契約）。
                    self._save_wikiru_checkpoint(update)
                    logger.info("Wikiru JP checkpoint updated: %s", update)
                elif source_name == SOURCE_NAME_FANDOM:
                    # t_80117418: Fandom GL 的 checkpoint 推進。cursor_json
                    # 內含 last_seen_text_sha256 / last_seen_url /
                    # last_seen_text_snippet（per
                    # ``FandomCollector.fetch_recent_posts`` 契約）。
                    self._save_fandom_checkpoint(update)
                    logger.info("Fandom GL checkpoint updated: %s", update)
                elif source_name == SOURCE_NAME_POCKETTACTICS:
                    # t_e99d6284: Pocket Tactics GL 6th source
                    # checkpoint 推進。cursor_json 內含
                    # last_seen_text_sha256 / last_seen_article_modified_time
                    # / last_seen_parser_row_count / last_seen_url
                    # / last_seen_text_snippet（per
                    # ``PocketTacticsCollector.fetch_recent_posts`` 契約）。
                    self._save_pockettactics_checkpoint(update)
                    logger.info(
                        "Pocket Tactics GL checkpoint updated: %s", update
                    )
            elif source_name == SOURCE_NAME_TWITTER and twitter_failed:
                # 等價於原 `elif twitter_failed: logger.warning(...)`；
                # 沒有新貼文（update 為 None）時本來就不會有 warning。
                logger.warning(
                    "Twitter/Nitter checkpoint NOT advanced — source_unavailable: %s",
                    ", ".join(self._source_unavailable),
                )
            elif source_name == SOURCE_NAME_FACEBOOK and facebook_failed:
                logger.warning(
                    "Facebook checkpoint NOT advanced — source_unavailable: %s",
                    ", ".join(self._source_unavailable),
                )
            elif source_name == SOURCE_NAME_BAHAMUT and bahamut_failed:
                logger.warning(
                    "Bahamut checkpoint NOT advanced — source_unavailable: %s",
                    ", ".join(self._source_unavailable),
                )
            elif source_name == SOURCE_NAME_WIKIRU and wikiru_failed:
                # t_80117418: 兩條補充來源各自獨立 warning — 與 P1-C
                # 既有的 per-source warning 對稱，但語氣刻意較弱
                # （不參與 server_health_fail）。
                logger.warning(
                    "Wikiru JP checkpoint NOT advanced — source_unavailable: %s",
                    ", ".join(self._source_unavailable),
                )
            elif source_name == SOURCE_NAME_FANDOM and fandom_failed:
                logger.warning(
                    "Fandom GL checkpoint NOT advanced — source_unavailable: %s",
                    ", ".join(self._source_unavailable),
                )

    # ── Pipeline resume helpers ─────────────────────────────────────────────────

    def _recover_incomplete_posts(
        self,
        metrics: dict,
        is_cold_start_bahamut: bool = False,
        is_cold_start_wikiru: bool = False,
        is_cold_start_fandom: bool = False,
        is_cold_start_pockettactics: bool = False,
    ) -> tuple[list[dict], set[int]]:
        """
        Recover posts stuck at intermediate pipeline stages (spec §11 P4).

        Called before fresh collector runs so that posts from a previous
        interrupted cycle are processed before new posts enter the pipeline.
        Each stage changes the post's state so it won't be re-picked up by
        subsequent queries within the same cycle.

        Three layers are covered:
          1. raw_posts without coarse_filter_results  → coarse filter
          2. coarse-passed posts without LLM attempt    → LLM extraction
          3. extracted but unpublished codes           → publisher

        Returns:
            A list of LLM batch failure dicts (the same shape as
            ``LLMFineFilter.last_extraction_failures``). Used by the caller
            to fail-closed (t_f8b16b11 F2) when the resume LLM step loses
            batches.

        t_2b0f061a: ``is_cold_start_bahamut`` is True when the Bahamut
        checkpoint was None at the start of the cycle. Layer 2 uses it to
        apply the cold-start baseline suppression gate — every code
        extracted from a Bahamut synthetic post during resume is tagged
        ``publish_state='baseline_suppressed'`` so it never enters the
        publish queue. This is essential for the case where a previous
        cycle crashed after collecting Bahamut posts but before extracting
        their codes: the next cycle's resume must still treat those codes
        as baseline, not as new.

        t_7c3c24b1 B2: ``is_cold_start_wikiru`` /
        ``is_cold_start_fandom`` extend the same gate to the two wiki /
        promo-page sources. The platform key (``wikiru_jp`` /
        ``fandom_gl``) decides which gate fires — wikiru posts use
        ``wikiru_cold_start_baseline``, fandom posts use
        ``fandom_cold_start_baseline``. The bahamut gate is unchanged.

        ``is_cold_start_pockettactics`` applies the same sticky gate to
        persisted Pocket Tactics posts recovered in Layer 2. Without it,
        an interrupted first snapshot resumes as ``publish_state='new'``
        even though the equivalent fresh path is baseline-suppressed.
        """
        recovery_failures: list[dict] = []
        # Establish an empty current-call state even when resume has no LLM
        # candidates. run_cycle reads these counters immediately afterward;
        # leaving a prior scheduler cycle's values here would create a false
        # failure streak.
        self.llm_filter.last_extraction_failures = []
        self.llm_filter.last_batches_attempted = 0
        self.llm_filter.last_batches_succeeded = 0

        # Layer 1: raw_posts → coarse filter
        unprocessed = db.get_unprocessed_raw_posts(limit=200)
        if unprocessed:
            logger.info("Resume: recovering %d raw_posts without coarse filter", len(unprocessed))
            for post in unprocessed:
                result = coarse_filter(
                    text=post["text"],
                    is_retweet=bool(post.get("is_retweet")),
                    has_image=bool(post.get("has_image")),
                    platform=post.get("platform", ""),
                )
                db.upsert_coarse_filter_result(
                    post_id=post["id"],
                    score=result["score"],
                    signals=result["matched_signals"],
                    passed=result["passed"],
                )
                if result["verdict"] == "passed":
                    metrics["posts_coarse_passed"] = metrics.get("posts_coarse_passed", 0) + 1

        # Layer 2: coarse-passed → parser-primary extraction (t_9a37bfee)
        # Mirror fresh Step 5: Wikiru / Fandom 平台先 deterministic
        # parser，0 row 才 fallback LLM；其他平台維持既有 LLM 行為。
        # Fandom expired rows 在 parser boundary (include_expired=False)
        # 直接被過濾掉，不會進 extracted_codes、不會進 publish queue。
        needing_llm = db.get_coarse_passed_unprocessed(limit=200)
        if needing_llm:
            logger.info(
                "Resume: processing %d coarse-passed post(s) "
                "(parser-primary dispatch, LLM fallback on parser 0 row)",
                len(needing_llm),
            )
            # t_9a37bfee: parser-primary dispatch mirrors the fresh
            # Step 5 block above. In t_3800999d the dispatch has been
            # collapsed into the single ``dispatch_parser_primary(post)``
            # helper so both call sites share the same decision tree;
            # the resume path only differs by first restoring the
            # collector hint from ``raw_json`` (handled below) and by
            # tracking the per-cycle metrics.
            parser_extractions: list[dict] = []
            llm_candidates: list[dict] = []
            # t_cdaf93c5 B1: collect parser-handled marker INTENT in
            # the dispatch loop rather than calling
            # ``db.mark_parser_handled`` immediately. The marker write
            # belongs AFTER the canonical winner insert + provenance
            # recording commit — a fault in either persistence step
            # must NOT leave a post falsely marked complete. The intent
            # tuple ``(post_id, parser_label)`` is flushed in the same
            # AFTER-insert block where ``resume_bahamut_parser_ids``
            # markers are written further below.
            resume_parser_marker_intents: list[tuple[str, str]] = []
            for post in needing_llm:
                # t_0d202474: resume Layer 2 從 ``raw_posts`` 讀回
                # 的 post 沒有 collector hint（hint 是 collector transient
                # state，不會被 ``db.upsert_raw_post`` 寫進 row）。  在
                # 呼叫 ``assess_parser_completeness`` 之前先從
                # ``raw_json`` 還原 Wikiru / Fandom hint，讓 resume
                # 走同一份 hint-based completeness 判斷（與 fresh
                # Step 5 等價）；hint 缺失時自然退到 REASON_NO_HINT
                # legacy short-circuit（既有契約）。
                _restore_parser_hint(post)
                out = dispatch_parser_primary(post)
                if out["parser_extractions"]:
                    parser_extractions.extend(out["parser_extractions"])
                if out["partial_row_count"]:
                    metrics["parser_partial_extractions"] = (
                        metrics.get("parser_partial_extractions", 0)
                        + out["partial_row_count"]
                    )
                if out["to_llm"]:
                    llm_candidates.append(post)
                if out["marker_parsername"]:
                    resume_parser_marker_intents.append(
                        (post.get("id", ""), out["marker_parsername"]),
                    )
                if out["incomplete_reason"]:
                    logger.warning(
                        "t_22a7356d W3 resume %s parser incomplete "
                        "for post_id=%s reason=%s; falling back to LLM "
                        "(no mark_parser_handled).",
                        (post.get("platform") or "").lower(),
                        post.get("id", ""), out["incomplete_reason"],
                    )
                    metrics["parser_quality_incomplete"] = (
                        metrics.get("parser_quality_incomplete", 0) + 1
                    )
            if llm_candidates:
                extracted = self.llm_filter.extract_codes(llm_candidates)
            else:
                # Parser-only resume must not inherit per-call LLM state from
                # a previous scheduler cycle. No extract_codes() call occurred,
                # so every local LLM counter and failure list below is zero.
                extracted = []
            # t_9a37bfee: deterministic 結果先送進 DB，順序與
            # fresh Step 5 一致（parser_extractions + LLM
            # extracted）。後續 insert path iterate over這個
            # combined list，行為對外等同 fresh Step 5。
            all_extracted = parser_extractions + extracted
            # t_7ba66bcd: capture Bahamut parser-handled post IDs from
            # the LLM filter for the SAME reason fresh Step 5 captures
            # them — the deterministic Bahamut parser inside
            # ``extract_codes`` records handled posts in
            # ``last_parser_handled_ids`` and the marker MUST be
            # persisted AFTER the resume insert commits, otherwise the
            # next cycle's resume query will reselect the post and
            # re-parse it (the original production-run-120 regression).
            resume_bahamut_parser_ids = (
                set(
                    getattr(
                        self.llm_filter,
                        "last_parser_handled_ids",
                        set(),
                    ) or set()
                )
                if llm_candidates else set()
            )
            resume_bahamut_parser_rows = (
                int(getattr(
                    self.llm_filter, "last_bahamut_parser_rows", 0,
                ) or 0)
                if llm_candidates else 0
            )
            resume_llm_input_posts = (
                int(getattr(
                    self.llm_filter,
                    "last_llm_input_posts",
                    len(llm_candidates),
                ) or 0)
                if llm_candidates else 0
            )
            resume_llm_result_rows = (
                int(getattr(
                    self.llm_filter,
                    "last_llm_result_rows",
                    len(extracted),
                ) or 0)
                if llm_candidates else 0
            )
            resume_direct_parser_rows = len(parser_extractions)
            resume_direct_parser_post_ids = {
                str(item.get("post_id", ""))
                for item in parser_extractions
                if item.get("post_id")
            }
            metrics["llm_batches"] = metrics.get("llm_batches", 0) + (
                getattr(self.llm_filter, "_batches_count", 0)
                if llm_candidates else 0
            )
            # t_f8b16b11 F2: same fail-closed signal as Step 5. The resume
            # path is the fallback when a previous cycle crashed mid-LLM
            # so failures here are exactly the ones we most need to
            # surface.
            failed = (
                getattr(self.llm_filter, "last_extraction_failures", []) or []
                if llm_candidates else []
            )
            attempted = (
                getattr(self.llm_filter, "last_batches_attempted", 0) or 0
                if llm_candidates else 0
            )
            succeeded = (
                getattr(self.llm_filter, "last_batches_succeeded", 0) or 0
                if llm_candidates else 0
            )
            recovery_failures = list(failed)
            resume_total_parser_rows = (
                resume_direct_parser_rows + resume_bahamut_parser_rows
            )
            resume_total_parser_posts = len(
                resume_direct_parser_post_ids | resume_bahamut_parser_ids
            )
            metrics["resume_deterministic_parser_rows"] = (
                resume_total_parser_rows
            )
            metrics["resume_bahamut_parser_rows"] = (
                resume_bahamut_parser_rows
            )
            metrics["resume_llm_input_posts"] = resume_llm_input_posts
            metrics["resume_llm_rows"] = resume_llm_result_rows

            if llm_candidates:
                logger.info(
                    "Resume extraction: deterministic parser_rows=%d "
                    "(direct_rows=%d, bahamut_rows=%d, parser_posts=%d); "
                    "LLM rows=%d for %d input posts (batches: %d/%d "
                    "succeeded, %d failed)",
                    resume_total_parser_rows,
                    resume_direct_parser_rows,
                    resume_bahamut_parser_rows,
                    resume_total_parser_posts,
                    resume_llm_result_rows,
                    resume_llm_input_posts,
                    succeeded,
                    attempted,
                    len(failed),
                )
            if failed:
                logger.error(
                    "Resume: LLM batch failures: %d/%d batches lost",
                    len(failed), attempted,
                )
            elif not llm_candidates:
                # No LLM candidates at all — every coarse-passed post
                # in this resume batch was handled by deterministic
                # parser (Wikiru / Fandom only). Surface this in the
                # cycle log so it's observable that LLM quota was
                # not consumed for extraction.
                parser_codes = sum(
                    len(it.get("codes_found") or []) for it in parser_extractions
                )
                logger.info(
                    "Resume: all %d coarse-passed post(s) handled by "
                    "deterministic parser (Wikiru / Fandom primary "
                    "extraction); %d code(s) written, LLM not invoked.",
                    len(needing_llm), parser_codes,
                )
            # t_a212d9d6 Fix #1 + #2 + #4: flatten the resume Layer 2
            # observations, reconcile once globally, then insert
            # winners. Mirror of the fresh Step 5 logic — without
            # this, a Bahamut resume observation could silently win
            # the reconciliation against a later official Facebook
            # observation because the reconciler was previously
            # invoked per-item.
            resume_post_ids = [
                item.get("post_id", "") for item in all_extracted
                if item.get("post_id")
            ]
            resume_post_context = build_post_context_lookup(
                resume_post_ids,
                fallback_raw_posts=list(needing_llm),
            )
            resume_observations = _build_observation_rows(
                all_extracted, resume_post_context,
            )
            resume_winners = (
                reconcile_same_cycle_observations(resume_observations)
                if resume_observations else []
            )
            # Pre-compute cold-start suppression reason for each
            # post_id seen in the resume batch. Resume Layer 2 only
            # sees posts the prior cycle crashed on; the same
            # baseline gate as fresh Step 5 fires per post_id.
            resume_cold_start: dict[str, str] = {}
            if is_cold_start_bahamut:
                for rp in needing_llm:
                    if (rp.get("platform") or "").lower() == "bahamut":
                        resume_cold_start[rp.get("id", "")] = (
                            "bahamut_cold_start_baseline"
                        )
            if is_cold_start_wikiru:
                for rp in needing_llm:
                    if (rp.get("platform") or "").lower() == "wikiru_jp":
                        resume_cold_start[rp.get("id", "")] = (
                            "wikiru_cold_start_baseline"
                        )
            if is_cold_start_fandom:
                for rp in needing_llm:
                    if (rp.get("platform") or "").lower() == "fandom_gl":
                        resume_cold_start[rp.get("id", "")] = (
                            "fandom_cold_start_baseline"
                        )
            if is_cold_start_pockettactics:
                for rp in needing_llm:
                    if (
                        (rp.get("platform") or "").lower()
                        == "pockettactics_gl"
                    ):
                        resume_cold_start[rp.get("id", "")] = (
                            "pockettactics_cold_start_baseline"
                        )
            for winner in resume_winners:
                code_str = winner.get("code", "")
                if not code_str:
                    continue
                winner_post_id = winner.get("post_id", "")
                winner_authority = (
                    resume_post_context.get(winner_post_id, {}).get(
                        "source_authority"
                    )
                    or winner.get("source_authority")
                    or authority_for_platform("")
                )
                item_reward = str(winner.get("reward_description") or "")
                item_expiry_hint = str(winner.get("expiry_hint") or "")
                item_source_url = str(winner.get("source_url") or "")
                suppressed_reason = resume_cold_start.get(winner_post_id)
                result = db.insert_extracted_code_with_provenance(
                    post_id=winner_post_id,
                    code=code_str,
                    server=winner.get("server", "UNKNOWN"),
                    source_authority=winner_authority,
                    reward_description=item_reward,
                    expiry_hint=item_expiry_hint,
                    code_in_image=False,
                    confidence=None,
                    source_url=item_source_url,
                    publish_state=(
                        "baseline_suppressed"
                        if suppressed_reason is not None else None
                    ),
                    publish_suppressed_reason=suppressed_reason,
                )
                if result["inserted"]:
                    metrics["codes_inserted"] = (
                        metrics.get("codes_inserted", 0) + 1
                    )
                    if suppressed_reason is not None:
                        logger.info(
                            "  Resume: code BASELINE SUPPRESSED (%s): %s [%s] — "
                            "first snapshot, not eligible for publish",
                            suppressed_reason, code_str,
                            winner.get("server"),
                        )
                elif result["provenance_recorded"]:
                    logger.info(
                        "  Resume: code %s [%s] already canonicalised; "
                        "observation recorded as provenance "
                        "(authority=%s, source_post=%s)",
                        code_str, winner.get("server"),
                        winner_authority, winner_post_id,
                    )

            # Build the set of WINNER OBSERVATION identities to skip.
            # Each canonical winner is uniquely identified by
            # ``(code, server, post_id)`` — round-3 fix to avoid
            # globally skipping a post_id just because it won one code.
            resume_winner_obs_identities = {
                (
                    normalize_code(w.get("code") or ""),
                    normalize_server(w.get("server") or ""),
                    w.get("post_id", "") or "",
                )
                for w in resume_winners
            }
            for obs in resume_observations:
                obs_post_id = obs.get("post_id", "")
                if not obs_post_id:
                    continue
                code_n = normalize_code(obs.get("code") or "")
                server_n = normalize_server(obs.get("server") or "")
                if not code_n or not server_n:
                    continue
                if (code_n, server_n, obs_post_id) in resume_winner_obs_identities:
                    # The canonical row already represents this exact
                    # observation — skip the duplicate write.
                    continue
                code_id = db.get_code_id_by_canonical_identity(
                    code_n, server_n,
                )
                if code_id is None:
                    continue
                obs_authority = (
                    obs.get("source_authority")
                    or resume_post_context.get(obs_post_id, {}).get(
                        "source_authority"
                    )
                    or authority_for_platform("")
                )
                recorded = db.record_code_provenance(
                    code_id,
                    source_authority=obs_authority,
                    post_id=obs_post_id,
                    post_url=obs.get("source_url") or "",
                )
                if recorded:
                    logger.info(
                        "  Resume: code %s [%s] loser observation "
                        "recorded as provenance (authority=%s, "
                        "source_post=%s)",
                        code_n, server_n,
                        obs_authority, obs_post_id,
                    )

            # t_7ba66bcd: persist the Bahamut parser-handled marker for
            # any post that the LLM filter's deterministic Bahamut
            # parser emitted (i.e. posts routed through
            # ``LLMFineFilter.extract_codes`` rather than the inline
            # Wikiru / Fandom / Pocket Tactics parsers). Same fail-closed
            # contract as fresh Step 5: the marker only lands AFTER the
            # canonical / provenance inserts commit. A crash before that
            # leaves the post eligible (no marker), and the next cycle
            # re-parses it — the UNIQUE(code, server) index prevents
            # duplicate publishes even if the parser succeeds twice.
            for post_id in resume_bahamut_parser_ids:
                try:
                    db.mark_parser_handled(post_id, "bahamut")
                except Exception as exc:  # noqa: BLE001 — never fatal
                    logger.warning(
                        "t_7ba66bcd: resume mark_parser_handled failed "
                        "for Bahamut post_id=%s: %s; the next cycle will "
                        "re-run the deterministic parser (regression-safe)",
                        post_id, exc,
                    )

            # t_cdaf93c5 B1: persist the Wikiru / Fandom / Pocket
            # Tactics / Facebook parser-handled marker intents in the
            # same AFTER-insert block. The dispatch loop above
            # collected ``(post_id, parser_label)`` tuples without
            # committing any marker; we flush them here, after every
            # canonical winner insert + provenance recording for the
            # resume batch has committed. A fault in any prior
            # persistence step leaves the marker count at 0 for that
            # post so the next cycle reselects it (the parser /
            # UNIQUE(code, server) index guard the dedup).
            resume_parser_markers_written = 0
            for post_id, parser_label in resume_parser_marker_intents:
                if not post_id:
                    continue
                try:
                    db.mark_parser_handled(post_id, parser_label)
                    resume_parser_markers_written += 1
                except Exception as exc:  # noqa: BLE001 — never fatal
                    logger.warning(
                        "t_cdaf93c5 B1: resume mark_parser_handled "
                        "failed for %s post_id=%s: %s; the next cycle "
                        "will re-run the deterministic parser "
                        "(regression-safe, no data loss)",
                        parser_label, post_id, exc,
                    )
            if resume_parser_markers_written:
                metrics["parser_markers_written"] = (
                    metrics.get("parser_markers_written", 0)
                    + resume_parser_markers_written
                )
                logger.info(
                    "t_cdaf93c5 B1: persisted parser-handled marker for "
                    "%d resume Wikiru/Fandom/PocketTactics/Facebook "
                    "post(s) AFTER insert + provenance; next cycle's "
                    "resume query will skip them",
                    resume_parser_markers_written,
                )

        # Layer 3: extracted but unpublished → publisher
        # Per t_fcd26825: route through the same cross-server composite path
        # as Step 7 so a resume of N codes from a prior interrupted cycle
        # produces exactly one cross-server composite post (not per-server
        # composite batches that would multiply payloads and violate the
        # "single composite post per run_cycle" invariant).
        #
        # t_c2fe4465 Blocker 1 fix: when cross-server composite overflow leaves
        # some codes unpublished (cross_omitted), those IDs must be returned to
        # the caller so Step 7 can exclude them. Otherwise the same overflow
        # codes are picked up again in the same run_cycle, causing a second
        # publish_batch call that violates the "one post per run_cycle" invariant.
        unpublished = db.get_codes_needing_publish(limit=200)
        # t_c2fe4465: resume overflow deferred IDs — codes processed by resume
        # this cycle but omitted due to 300-grapheme overflow. Step 7 must
        # exclude them to avoid a second publish_batch in the same run_cycle.
        resume_deferred_ids: set[int] = set()
        if unpublished:
            logger.info("Resume: publishing %d unpublished codes", len(unpublished))
            # t_fcd26825: mirror Step 7's logic — cross-server composite first,
            # one payload total; omitted entries stay unpublished with warning.
            cross_text, cross_kept, cross_per_server = format_cross_server_composite_post(
                unpublished,
                hashtag_set_index=0,
            )
            cross_omitted: list[dict] = []
            batch_payloads: list[tuple[list[int], str]] = []
            single_payloads: list[tuple[int, str]] = []
            skipped: list[dict] = []
            if cross_text is not None and cross_kept:
                all_kept_ids = [e["id"] for e in cross_kept]
                batch_payloads = [(all_kept_ids, cross_text)]
                cross_omitted = [e for e in unpublished if e["id"] not in all_kept_ids]
                if cross_omitted:
                    # t_c2fe4465: these IDs were processed by resume this cycle
                    # but omitted due to 300-grapheme overflow. Track them so
                    # Step 7 excludes them and no second publish_batch fires.
                    # t_00632196 R2: also serves as the "skip Step 7 entirely"
                    # signal — non-empty set means resume had overflow.
                    resume_deferred_ids = {e["id"] for e in cross_omitted}
                    omitted_by_server: dict[str, int] = {}
                    for e in cross_omitted:
                        srv = e.get("server", "UNKNOWN")
                        omitted_by_server[srv] = omitted_by_server.get(srv, 0) + 1
                    logger.warning(
                        "Resume: %d code(s) omitted due to 300-grapheme limit "
                        "(per-server breakdown: %s); left unpublished",
                        len(cross_omitted), omitted_by_server,
                    )
            else:
                # Cross-server didn't fit or returned nothing — fall back to
                # per-server composite path (same as Step 7 fallback).
                batch_payloads, single_payloads, skipped = _build_publish_payloads(
                    unpublished,
                )
                if skipped:
                    # t_00632196 R2: per-server fallback also tracks skipped
                    # IDs as resume_deferred_ids. Without this, a resume that
                    # falls back to per-server composite and still overflows
                    # would NOT signal Step 7 to skip — and we'd violate the
                    # one-publish_batch-per-cycle invariant.
                    resume_deferred_ids = {e["id"] for e in skipped}
                    logger.warning(
                        "Resume: skipped %d code(s) — formatter could not fit "
                        "the full code in a 300-grapheme post; left unpublished",
                        len(skipped),
                    )
            published_batches = 0
            if batch_payloads:
                published_batches = self.publisher.publish_batch(batch_payloads)
                metrics["published_count"] = metrics.get("published_count", 0) + published_batches
            published_singles = 0
            if single_payloads:
                published_singles = self.publisher.publish_new_codes(single_payloads)
            metrics["published_count"] = metrics.get("published_count", 0) + published_singles
            metrics["published_batches"] = metrics.get("published_batches", 0) + published_batches
            metrics["published_singles"] = metrics.get("published_singles", 0) + published_singles
            # t_fcd26825: published_skipped = omitted (cross-server) or formatter-skipped (per-server)
            metrics["published_skipped"] = len(cross_omitted) or len(skipped)

        # t_f8b16b11 F2: return the per-call LLM failure list so the
        # caller (run_cycle) can fail-closed when the resume LLM step
        # lost batches. Empty list = no failures.
        #
        # t_c2fe4465: also return resume_deferred_ids so Step 7 can exclude
        # codes that overflowed from resume this cycle (avoids second batch).
        return recovery_failures, resume_deferred_ids

    # ── Collector wrappers with error isolation ────────────────────────────────

    def _collect_twitter(
        self, checkpoint: dict | None
    ) -> tuple[list[dict], dict | None]:
        """Fetch Twitter/Nitter GL/JP posts.

        Returns ``(posts, checkpoint_update)``. Twitter/Nitter
        availability is tracked via ``self._twitter_ok``:

        * ``_twitter_ok = True`` only when the collector actually
          produced posts (or a non-empty checkpoint_update) for at
          least one of the GL/JP accounts.
        * ``_twitter_ok = False`` when ALL configured Nitter
          instances (primary + fallbacks) are unavailable across
          BOTH servers — the collector returns an ``error_label``
          in that case so the cycle surfaces
          ``twitter_source_unavailable`` and the caller can keep
          the failure observable in the pipeline row.

        Per-server Nitter outage (audit H1) is recorded in
        ``self._twitter_unavailable_servers`` as a list of server
        keys whose Nitter primary+fallbacks all failed. A partial
        outage (one server up, one down) keeps ``_twitter_ok=True``
        — the working server's posts flow through — but the
        ``_update_checkpoints`` step still emits
        ``nitter_<SERVER>_source_unavailable`` so the dashboard can
        see exactly which server is degraded.

        Pre-P1-fix bug: the collector only returned
        ``(posts, checkpoint_update)`` and the wrapper set
        ``_twitter_ok = True`` for any list, so a real Nitter
        outage (collector returns ``([], None)``) was recorded as
        a healthy cycle. See P1 audit B1 (t_fb869948).

        Per-source enable flag (t_7c3c24b1 B1): when
        ``config.ENABLE_TWITTER`` is False, the wrapper
        short-circuits BEFORE touching the collector. It marks
        ``_twitter_ok = True`` (the source is intentionally
        disabled, not failing) and clears the per-server
        outage signal, so the disabled source is treated as
        a healthy empty result — it must NOT trigger
        ``twitter_source_unavailable`` or any per-server
        ``nitter_<SERVER>_source_unavailable`` tag. This lets
        an operator turn a source off in production without
        confusing the on-call dashboard with a fake outage.
        """
        self._twitter_ok = False
        # H1: reset the per-server signal at the top of every collect
        # so a partial outage from a previous collect attempt does
        # NOT leak into the next cycle's source_unavailable list.
        self._twitter_unavailable_servers = []
        if not config.ENABLE_TWITTER:
            # t_7c3c24b1 B1: source intentionally disabled by env
            # flag. Treat as a healthy empty result so the rest of
            # the cycle continues with the other 4 sources; do NOT
            # call the collector, do NOT raise, do NOT append
            # ``twitter_source_unavailable`` or any per-server
            # ``nitter_<SERVER>_source_unavailable`` tag.
            logger.info("Twitter/Nitter disabled by env (ENABLE_TWITTER=false)")
            self._twitter_ok = True
            return [], None
        try:
            result = self.twitter_collector.fetch_recent_tweets(
                checkpoint=checkpoint
            )
        except Exception as exc:
            logger.warning(
                "Twitter/Nitter collector raised: %s — treating as empty",
                exc,
            )
            return [], None

        # Defensive: collector contract is 4-tuple after audit H1.
        # Older / mocked callers may still return 2-tuple or 3-tuple,
        # so normalise to keep the wrapper backwards-compatible with
        # existing test monkeypatches. This mirrors the seam we
        # already used for the 2-tuple → 3-tuple migration in P1.
        if not isinstance(result, tuple):
            logger.warning(
                "Twitter/Nitter collector returned %s — treating as empty",
                type(result).__name__,
            )
            return [], None
        if len(result) == 4:
            posts, update, error_label, unavailable_servers = result
            # H1: capture the per-server signal. Coerce to list for
            # the defensive contract — a buggy mock might return a
            # tuple / set / None and we want a stable list shape for
            # ``_update_checkpoints``.
            if isinstance(unavailable_servers, (list, tuple)):
                self._twitter_unavailable_servers = [
                    str(server) for server in unavailable_servers
                ]
            elif unavailable_servers is None:
                self._twitter_unavailable_servers = []
            else:
                logger.warning(
                    "Twitter/Nitter collector returned unavailable_servers "
                    "of unexpected type %s — ignoring",
                    type(unavailable_servers).__name__,
                )
                self._twitter_unavailable_servers = []
        elif len(result) == 3:
            posts, update, error_label = result
            # 3-tuple backward-compat: ``error_label`` set means
            # every configured Nitter account is unavailable. Mirror
            # the new 4-tuple semantics by recording all configured
            # server keys. Without an ``error_label`` the legacy
            # caller had no way to signal partial outage, so we
            # leave the per-server list empty (the
            # ``compute_nitter_per_server_unavailable_tags`` helper
            # safely no-ops on ``[]``).
            if error_label:
                self._twitter_unavailable_servers = list(
                    config.TWITTER_ACCOUNTS.keys()
                )
        elif len(result) == 2:
            posts, update = result
            error_label = None
        else:
            logger.warning(
                "Twitter/Nitter collector returned %d-tuple — treating as empty",
                len(result),
            )
            return [], None

        if not isinstance(posts, list):
            logger.warning(
                "Twitter/Nitter collector returned non-list posts=%s — "
                "treating as empty",
                type(posts).__name__,
            )
            return [], None

        # Per P1 audit B1: explicit error_label from the collector
        # means every configured Nitter account was unreachable.
        # Do NOT mark twitter_ok in that case — otherwise the
        # ``_update_checkpoints`` health policy would silently
        # swallow a real Nitter outage. The exception path above
        # (collector raised) also keeps _twitter_ok = False, but
        # the 3-tuple / 4-tuple return is the supported / documented
        # seam for "all instances down" in production.
        if error_label:
            logger.warning(
                "Twitter/Nitter collector reports source unavailable: %s — "
                "leaving _twitter_ok=False",
                error_label,
            )
            return posts, update

        self._twitter_ok = True
        return posts, update

    def _collect_facebook(self, checkpoint: dict | None) -> tuple[list[dict], dict | None]:
        """Fetch Facebook via FetchRSS. Returns (posts, checkpoint_update).

        Facebook HTTP/parse failure is tracked via _facebook_ok flag only.
        _update_checkpoints() reads _facebook_ok to append facebook_source_unavailable
        and skip checkpoint updates. This keeps the source_unavailable observability
        signal non-fatal — pipeline status stays 'done' regardless of Facebook failure.
        Bahamut still runs and is the universal fallback.

        Per-source enable flag (t_7c3c24b1 B1): when
        ``config.ENABLE_FACEBOOK`` is False the wrapper short-circuits
        to a healthy empty result, sets ``_facebook_ok = True`` (the
        source is intentionally disabled, not failing), and returns
        ``([], None)``. The collector is NOT called; no exception is
        raised; no ``facebook_source_unavailable`` tag is appended.
        """
        self._facebook_ok = False
        if not config.ENABLE_FACEBOOK:
            # t_7c3c24b1 B1: source intentionally disabled by env
            # flag. Treat as a healthy empty result so the rest of
            # the cycle continues with the other 4 sources; do NOT
            # call the collector, do NOT raise, do NOT append
            # ``facebook_source_unavailable``.
            logger.info("Facebook disabled by env (ENABLE_FACEBOOK=false)")
            self._facebook_ok = True
            return [], None
        try:
            result = self.facebook_collector.fetch_recent_posts(checkpoint=checkpoint)
            # Log malformed returns but do not treat them as failures.
            # Only actual HTTP/parse errors (error_label set) mark Facebook unavailable.
            if not isinstance(result, tuple) or len(result) != 3:
                logger.warning(
                    "Facebook collector returned %s (type=%s) — treating as empty",
                    result, type(result).__name__,
                )
                # Treat malformed return as healthy empty (allow pipeline to continue).
                # The collector returned something unexpected, not a confirmed failure.
                self._facebook_ok = True
                return [], None
            posts, update, error_label = result
            if not isinstance(posts, list):
                logger.warning("Facebook collector returned %s — treating as empty", type(posts).__name__)
                self._facebook_ok = True
                return [], None
            # HTTP/parse error: _facebook_ok stays False → checkpoint NOT updated
            # (fail-closed). _update_checkpoints() appends facebook_source_unavailable.
            # Pipeline status stays 'done' (not 'failed') per B3 spec.
            if error_label:
                return posts, update  # posts may be [] from collector error path
            self._facebook_ok = True
            return posts, update
        except Exception as exc:
            logger.warning("Facebook collector failed: %s — treating as empty", exc)
            return [], None

    def _collect_bahamut(self, checkpoint: dict | None) -> tuple[list[dict], dict | None]:
        """Fetch Bahamut posts. Returns (posts, checkpoint_update).

        Per-source enable flag (t_7c3c24b1 B1): when
        ``config.ENABLE_BAHAMUT`` is False the wrapper short-circuits
        to a healthy empty result, sets ``_bahamut_ok = True`` (the
        source is intentionally disabled, not failing), and returns
        ``([], None)``. The collector is NOT called; no exception is
        raised; no ``bahamut_source_unavailable`` tag is appended.

        Round-3: ``_load_bahamut_checkpoint`` sets a corruption marker
        on the checkpoint dict when the persisted ``cursor_json`` is
        truncated, invalid JSON, or decoded to a non-dict top-level.
        We must NOT forward a corrupted checkpoint to the collector
        (that path used to silently reinterpret the broken row as a
        legacy alias and overwrite the original bytes on the next
        save). Instead we flip ``_bahamut_ok`` to False, surface a
        diagnostic, leave the stored bytes untouched, and return
        ``([], None)`` so the checkpoint is not advanced.
        """
        self._bahamut_ok = False
        self._bahamut_error = None
        if not config.ENABLE_BAHAMUT:
            # t_7c3c24b1 B1: source intentionally disabled by env
            # flag. Treat as a healthy empty result; do NOT call
            # the collector, do NOT raise, do NOT append
            # ``bahamut_source_unavailable``.
            logger.info("Bahamut disabled by env (ENABLE_BAHAMUT=false)")
            self._bahamut_ok = True
            return [], None
        if isinstance(checkpoint, dict) and checkpoint.get("_bahamut_cursor_corrupted"):
            self._bahamut_error = (
                f"cursor_corrupted:{checkpoint.get('_bahamut_cursor_reason')}"
            )
            logger.warning(
                "Bahamut cursor_json is corrupted (%s) — fail-closed; "
                "prior checkpoint bytes preserved untouched",
                self._bahamut_error,
            )
            return [], None
        try:
            posts, update = self.bahamut_collector.fetch_recent_posts(checkpoint=checkpoint)
            if not isinstance(posts, list):
                self._bahamut_error = (
                    "invalid_return_type:" + type(posts).__name__
                )
                logger.warning(
                    "Bahamut collector returned %s — fail-closed; prior checkpoint preserved",
                    type(posts).__name__,
                )
                return [], None
            self._bahamut_ok = True
            return posts, update
        except Exception as exc:
            self._bahamut_error = f"{type(exc).__name__}:{exc}"
            logger.warning(
                "Bahamut collector failed: %s — fail-closed; prior checkpoint preserved",
                self._bahamut_error,
            )
            return [], None

    # ── t_80117418: Wikiru / Fandom 兩條「補充來源」的 collector wrapper ───────
    # 與 Bahamut wrapper 同形：reset 開頭 ok 旗標、try/except 包住
    # collector 呼叫，失敗時回 ([], None) 讓 caller 走原 fail-closed
    # 路徑。兩條來源都非 upstream，亦非跨 server fallback，故失效
    # 不升級 server_health_fail — 只單獨記
    # ``wikiru_source_unavailable`` / ``fandom_source_unavailable``。

    def _collect_wikiru(self, checkpoint: dict | None) -> tuple[list[dict], dict | None]:
        """Fetch Wikiru JP redemption-code page.

        ``_wikiru_ok`` 設 True only on a successful (no-exception)
        ``fetch_recent_posts`` call returning a list. The
        ``_update_checkpoints`` helper uses this flag to decide
        whether to record ``wikiru_source_unavailable``.

        Per-source enable flag (t_7c3c24b1 B1): when
        ``config.ENABLE_WIKIRU`` is False the wrapper short-circuits
        to a healthy empty result, sets ``_wikiru_ok = True`` (the
        source is intentionally disabled, not failing), and returns
        ``([], None)``. The collector is NOT called; no exception is
        raised; no ``wikiru_source_unavailable`` tag is appended.
        """
        self._wikiru_ok = False
        if not config.ENABLE_WIKIRU:
            # t_7c3c24b1 B1: source intentionally disabled by env
            # flag. Treat as a healthy empty result; do NOT call
            # the collector, do NOT raise, do NOT append
            # ``wikiru_source_unavailable``.
            logger.info("Wikiru JP disabled by env (ENABLE_WIKIRU=false)")
            self._wikiru_ok = True
            return [], None
        try:
            posts, update = self.wikiru_collector.fetch_recent_posts(checkpoint=checkpoint)
            if not isinstance(posts, list):
                logger.warning(
                    "Wikiru JP collector returned %s — treating as empty",
                    type(posts).__name__,
                )
                return [], None
            self._wikiru_ok = True
            return posts, update
        except Exception as exc:
            logger.warning("Wikiru JP collector failed: %s — treating as empty", exc)
            return [], None

    def _collect_fandom(self, checkpoint: dict | None) -> tuple[list[dict], dict | None]:
        """Fetch Fandom GL Promotional Code page.

        Same shape as ``_collect_wikiru``. ``_fandom_ok`` 設 True
        only on a successful collector call returning a list.

        Per-source enable flag (t_7c3c24b1 B1): when
        ``config.ENABLE_FANDOM`` is False the wrapper short-circuits
        to a healthy empty result, sets ``_fandom_ok = True`` (the
        source is intentionally disabled, not failing), and returns
        ``([], None)``. The collector is NOT called; no exception is
        raised; no ``fandom_source_unavailable`` tag is appended.
        """
        self._fandom_ok = False
        if not config.ENABLE_FANDOM:
            # t_7c3c24b1 B1: source intentionally disabled by env
            # flag. Treat as a healthy empty result; do NOT call
            # the collector, do NOT raise, do NOT append
            # ``fandom_source_unavailable``.
            logger.info("Fandom GL disabled by env (ENABLE_FANDOM=false)")
            self._fandom_ok = True
            return [], None
        try:
            posts, update = self.fandom_collector.fetch_recent_posts(checkpoint=checkpoint)
            if not isinstance(posts, list):
                logger.warning(
                    "Fandom GL collector returned %s — treating as empty",
                    type(posts).__name__,
                )
                return [], None
            self._fandom_ok = True
            return posts, update
        except Exception as exc:
            logger.warning("Fandom GL collector failed: %s — treating as empty", exc)
            return [], None

    # t_e99d6284: Pocket Tactics GL 6th source wrapper. Same shape as
    # ``_collect_wikiru`` / ``_collect_fandom`` — per-source enable flag
    # short-circuit, fail-closed on collector exceptions, healthy-empty
    # on structural drift (the collector raises ``ValueError`` when the
    # parser window is drifted; we keep ``_pockettactics_ok = False`` so
    # the source is marked unavailable but the cycle continues).
    def _collect_pockettactics(self, checkpoint: dict | None) -> tuple[list[dict], dict | None]:
        """Fetch Pocket Tactics GL ``Reverse: 1999 codes`` page.

        Per-source enable flag (t_7c3c24b1 B1, extended by t_e99d6284):
        when ``config.ENABLE_POCKETTACTICS`` is False the wrapper
        short-circuits to a healthy empty result, sets
        ``_pockettactics_ok = True`` (the source is intentionally
        disabled, not failing), and returns ``([], None)``. The collector
        is NOT called; no exception is raised; no
        ``pockettactics_source_unavailable`` tag is appended.
        """
        self._pockettactics_ok = False
        if not config.ENABLE_POCKETTACTICS:
            logger.info(
                "Pocket Tactics GL disabled by env (ENABLE_POCKETTACTICS=false)"
            )
            self._pockettactics_ok = True
            return [], None
        try:
            posts, update = self.pockettactics_collector.fetch_recent_posts(
                checkpoint=checkpoint
            )
            if not isinstance(posts, list):
                logger.warning(
                    "Pocket Tactics GL collector returned %s — treating as empty",
                    type(posts).__name__,
                )
                return [], None
            self._pockettactics_ok = True
            return posts, update
        except ValueError as exc:
            # Structural drift from the collector — parser window
            # missing anchor / truncated </ul>. Treat as source
            # unavailable (fail-closed) and let the cycle continue
            # with the other sources.
            logger.warning(
                "Pocket Tactics GL structural drift: %s — "
                "marking source unavailable, continuing cycle",
                exc,
            )
            return [], None
        except Exception as exc:
            logger.warning(
                "Pocket Tactics GL collector failed: %s — treating as empty",
                exc,
            )
            return [], None

    def run_startup_health_check(self) -> dict:
        """
        t_f8b16b11 F3 — cold-start health check.

        Validates that the bot's external dependencies are wired and ready
        before the first cycle runs. Each check is independent: a single
        failure does not mask the others, and the method never raises into
        the caller. The result is logged at INFO when everything is OK
        and at WARNING when any check failed, so an operator watching the
        cold-start log can spot misconfiguration without running a
        dedicated diagnostic script.

        Checks performed:
          1. ``storage_db``         — can we open the SQLite DB and run a
             trivial SELECT? (catches path/permission issues that would
             otherwise fail late inside ``run_cycle``.)
          2. ``llm_primary``        — is ``LLM_PRIMARY_BASE_URL`` AND
             ``LLM_PRIMARY_MODEL`` set? A missing primary puts the LLM
             filter in stub mode and the cycle will fail-closed at
             Step 5 (per F2).
          3. ``llm_fallback``       — if ANY of the three fallback env
             vars (``LLM_FALLBACK_BASE_URL``, ``LLM_FALLBACK_API_KEY``,
             ``LLM_FALLBACK_MODEL``) is set, ALL of them must be set.
             Partial config is a common footgun that produces a quiet
             primary-only path.
          4. ``bluesky_publisher``  — when ``PUBLISH_DRY_RUN=false``,
             ``BLUESKY_HANDLE`` AND ``BLUESKY_APP_PASSWORD`` must both
             be present. In dry-run mode (the default) the credential
             check is reported as OK and the actual values are never
             inspected. We never log the password itself, only its
             presence.
          5. ``publisher_formatter`` — delegates to
             ``publisher.formatter.health_check_formatter`` for the
             default ``TW`` server. The check runs against the in-repo
             fixtures (no DB / no network), so it is safe at cold start.

        Returns:
            ``{"ok": bool, "checks": [{"name", "ok", "detail"}, ...]}``
            where ``ok`` is the conjunction of every individual check.
        """
        checks: list[dict] = []

        # 1. Storage DB ──────────────────────────────────────────────────
        try:
            conn = db.get_connection()
            conn.execute("SELECT 1").fetchone()
            conn.close()
            checks.append({
                "name": "storage_db",
                "ok": True,
                "detail": f"reachable at {config.DB_PATH}",
            })
        except Exception as exc:  # noqa: BLE001 — operator diagnostic
            checks.append({
                "name": "storage_db",
                "ok": False,
                "detail": f"{exc.__class__.__name__}: {exc}",
            })

        # 2. LLM primary ─────────────────────────────────────────────────
        if config.LLM_PRIMARY_BASE_URL and config.LLM_PRIMARY_MODEL:
            checks.append({
                "name": "llm_primary",
                "ok": True,
                "detail": (
                    f"configured: {config.LLM_PRIMARY_BASE_URL} "
                    f"model={config.LLM_PRIMARY_MODEL}"
                ),
            })
        else:
            checks.append({
                "name": "llm_primary",
                "ok": False,
                "detail": (
                    "LLM_PRIMARY_BASE_URL or LLM_PRIMARY_MODEL not set; "
                    "LLM fine filter will run as a stub (Step 5 will "
                    "fail-closed per F2)"
                ),
            })

        # 3. LLM fallback (partial-config guard) ─────────────────────────
        fallback_set = [
            bool(config.LLM_FALLBACK_BASE_URL),
            bool(config.LLM_FALLBACK_API_KEY),
            bool(config.LLM_FALLBACK_MODEL),
        ]
        fallback_count = sum(fallback_set)
        if fallback_count == 0:
            checks.append({
                "name": "llm_fallback",
                "ok": True,
                "detail": "not configured (single-LLM mode is fine)",
            })
        elif fallback_count == 3:
            checks.append({
                "name": "llm_fallback",
                "ok": True,
                "detail": (
                    f"configured: {config.LLM_FALLBACK_BASE_URL} "
                    f"model={config.LLM_FALLBACK_MODEL}"
                ),
            })
        else:
            missing = [
                name
                for name, is_set in zip(
                    ["LLM_FALLBACK_BASE_URL", "LLM_FALLBACK_API_KEY",
                     "LLM_FALLBACK_MODEL"],
                    fallback_set,
                )
                if not is_set
            ]
            checks.append({
                "name": "llm_fallback",
                "ok": False,
                "detail": f"partial config; missing: {', '.join(missing)}",
            })

        # 4. Bluesky publisher credentials (only enforced in live mode) ──
        if config.PUBLISH_DRY_RUN:
            checks.append({
                "name": "bluesky_publisher",
                "ok": True,
                "detail": (
                    "dry-run mode (PUBLISH_DRY_RUN=true); "
                    "credentials not required"
                ),
            })
        elif config.BLUESKY_HANDLE and config.BLUESKY_APP_PASSWORD:
            # We never log the password value, only its presence.
            checks.append({
                "name": "bluesky_publisher",
                "ok": True,
                "detail": (
                    f"handle={config.BLUESKY_HANDLE} app_password=<set>"
                ),
            })
        else:
            missing_creds = []
            if not config.BLUESKY_HANDLE:
                missing_creds.append("BLUESKY_HANDLE")
            if not config.BLUESKY_APP_PASSWORD:
                missing_creds.append("BLUESKY_APP_PASSWORD")
            checks.append({
                "name": "bluesky_publisher",
                "ok": False,
                "detail": (
                    f"PUBLISH_DRY_RUN=false but missing: "
                    f"{', '.join(missing_creds)}"
                ),
            })

        # 5. Publisher formatter health (delegated, in-process) ──────────
        try:
            from publisher.formatter import health_check_formatter
            fmt_result = health_check_formatter(server="TW")
            fmt_ok = bool(fmt_result.get("ok"))
            checks.append({
                "name": "publisher_formatter",
                "ok": fmt_ok,
                "detail": (
                    f"server=TW checks={len(fmt_result.get('checks', []))} "
                    f"overall={'OK' if fmt_ok else 'FAIL'}"
                ),
            })
        except Exception as exc:  # noqa: BLE001 — operator diagnostic
            checks.append({
                "name": "publisher_formatter",
                "ok": False,
                "detail": (
                    f"health_check_formatter crashed: "
                    f"{exc.__class__.__name__}: {exc}"
                ),
            })

        overall_ok = all(c["ok"] for c in checks)
        passed = sum(1 for c in checks if c["ok"])
        if overall_ok:
            logger.info(
                "Cold-start health check OK (%d/%d checks passed)",
                passed, len(checks),
            )
        else:
            failed = [c for c in checks if not c["ok"]]
            logger.warning(
                "Cold-start health check DEGRADED — %d/%d checks failed: %s",
                len(failed), len(checks),
                "; ".join(f"{c['name']}: {c['detail']}" for c in failed),
            )

        return {"ok": overall_ok, "checks": checks}

    def _post_cold_start_health_check_if_first_success(self) -> bool:
        """
        t_bcb75587 — publish a one-shot cold-start health check post.

        The cold-start health check post uses ONE of two paths,
        depending on whether ``extracted_codes`` has a usable
        sample at the time of the call:

          * **Sample path** — at least one ``extracted_codes`` row
            passes ``_is_likely_redeem_code``. The post is the
            normal ``[Health Check OK]`` prefix over a real
            formatted code. Routed through
            ``self.publisher.publish_health_check(code_id, post_text)``
            (which writes a ``publish_attempts`` row keyed by
            ``code_id`` and returns ``(success, provider_post_id)``).

          * **Status path** — ``extracted_codes`` has no row that
            passes ``_is_likely_redeem_code`` (table is empty, every
            row is expired, or every row is multi-token prose the
            LLM wrote). The post is a pure system-status stamp
            (no redeem code). Routed through
            ``self.publisher.publish_health_check_status(post_text)``,
            which deliberately does NOT write to ``publish_attempts``
            (because ``publish_attempts.code_id`` is ``NOT NULL`` and
            references ``extracted_codes(id)``, and writing a
            sentinel would violate the "no HEALTH* synthetic code"
            contract). Returns ``(success, provider_post_id)``
            with the same shape as the sample path so the
            flag-flip rules below are identical.

        Contract (locks down the t_bcb75587 acceptance criteria
        and the B1 audit findings):

          1. Called by ``main()`` **only** after the first
             ``run_cycle()`` returns ``True``. If the first cycle
             fails (returns ``False`` or raises), ``main()`` does
             NOT call this method — the cycle's own failure signal
             is the truth, and a "fake OK" stamp would be worse
             than no stamp at all. This is the central bug
             Kaltsit originally flagged under t_205d2a14 B1.

          2. The sample path is fed by
             :func:`_find_real_cold_start_health_entry`, which
             reads ``extracted_codes`` directly via
             :func:`db.get_cold_start_health_sample` — NOT the
             publish queue, but scoped to rows the publish queue
             has already released. The sample is restricted to
             rows where ``published != 0`` OR ``publish_state != 'new'``,
             so ``baseline_suppressed`` rows (which have left the
             publish queue via the suppression gate) and
             already-published rows are eligible sample material,
             while publishable rows (``published=0`` AND
             ``publish_state='new'``) are **never** returned as a
             sample — a fresh-DB first cycle is exactly the case
             where the publish queue is empty BECAUSE the cold-start
             suppression gate did its job, so allowing only the
             released rows keeps the health check non-empty
             without re-broadcasting anything still in the queue.
             The sample excludes expired rows so the formatted
             body looks live. There is no publishable fallback:
             if no eligible row exists, the helper returns
             ``None`` and the status path (item 3) takes over.

          3. The status path is used when the sample helper
             returns no row. The post body is
             :func:`_format_cold_start_health_status_post`, which
             starts with ``[Health Check OK]`` and contains no
             all-caps ``HEALTH*`` / ``SYNTHETIC`` token, no
             redeem code. The status path does NOT insert a
             fake ``extracted_codes`` row either — that would
             be a synthetic placeholder and would violate the
             "no HEALTH* synthetic code" contract that
             ``SYNTHETIC_MARKERS`` regression test pins down.

          4. Success signal is ``publisher returns success=True``
             AND (in live mode) ``provider_post_id`` non-empty.
             This is the same per-mode validation the B1 audit
             locked down — the live publisher also writes
             ``publish_attempts`` rows for failures
             (``status='atproto_error'`` / ``'rate_limited'`` /
             ``'network_error'``), all with an empty
             ``provider_post_id``. We re-validate the same way
             on both paths so a transient Bluesky hiccup is
             never confused with a successful cold start.

          5. ``health_check_posted_v1`` is set to ``"1"``
             **only** after the publisher path returned a
             genuine success. The setting is re-read at the top
             of this method (not just the ``__init__``-time
             cache) so a previous run that finished the post is
             respected on a fresh process start. A second call
             in the same process also short-circuits.

          6. The publisher is best-effort. If it raises, we log
             a warning and return ``False`` without setting the
             persisted flag.

        Returns:
            ``True`` if the cold-start health check post was
            sent (or recorded in dry-run) and
            ``health_check_posted_v1`` is now ``"1"``.
            ``False`` for every failure / skip branch (already
            published, publisher raised, publisher returned
            ``success=False``, or — in live mode — empty
            ``provider_post_id``).
        """
        # Re-read the persisted flag in case another process flipped
        # it (e.g. crash recovery, parallel container, manual operator
        # intervention). The __init__-time cache can be stale.
        if db.get_setting("health_check_posted_v1", "0") == "1":
            self._health_check_already_published = True
            logger.info(
                "Cold-start health check: health_check_posted_v1=1 "
                "(already published in a previous run); skipping"
            )
            return False

        # Decide which path to use. The sample helper reads
        # ``extracted_codes`` directly (NOT the publish queue),
        # but scopes the WHERE clause to rows the publish queue
        # has already released (``published != 0`` OR
        # ``publish_state != 'new'``), so ``baseline_suppressed``
        # rows are still picked on a fresh DB while publishable
        # rows stay in the publish queue for the normal Step 7
        # path. When no eligible row exists, the helper returns
        # ``None`` and the status path below takes over — there
        # is no publishable fallback.
        real_entry = _find_real_cold_start_health_entry()
        code_id: int  # always bound; assigned in the else branch below
        if real_entry is None:
            # No real redeem-code-shaped row available. Fall back
            # to the system-status post. We do NOT skip: the
            # cold-start health check exists precisely to prove
            # the formatter + publisher wiring is alive even on a
            # first-cycle fresh-DB run, which is exactly when
            # this fallback fires. The status post carries no
            # code and no HEALTH* synthetic marker.
            logger.info(
                "Cold-start health check: no extracted_codes row "
                "passed _is_likely_redeem_code (table empty or all "
                "rows are multi-token prose / expired); using the "
                "system-status post path (no sample, no code drop)"
            )
            post_text = _format_cold_start_health_status_post()
            path_label = "status"
            code_id_for_log: int | None = None
        else:
            code_id = int(real_entry["id"])
            post_text = _format_cold_start_health_post(real_entry)
            path_label = "sample"
            code_id_for_log = code_id

        # Route through the chosen publisher path. Both methods
        # are best-effort and share the same (success,
        # provider_post_id) return shape so the validation below
        # works for both. We use positional args (not kwargs) to
        # keep the call site stable for the existing test
        # ``fake_publish_health_check(code_id_arg, post_text)``
        # positional mock.
        try:
            if path_label == "status":
                success, provider_post_id = (
                    self.publisher.publish_health_check_status(post_text)
                )
            else:
                success, provider_post_id = (
                    self.publisher.publish_health_check(code_id, post_text)
                )
        except Exception as exc:  # noqa: BLE001 — observability must never break startup
            logger.warning(
                "Cold-start health check (%s path): publisher raised "
                "%s: %s; NOT setting health_check_posted_v1",
                path_label, type(exc).__name__, exc,
            )
            return False

        if not success:
            logger.warning(
                "Cold-start health check (%s path): publisher returned "
                "failure (provider_post_id=%r); NOT setting "
                "health_check_posted_v1",
                path_label, provider_post_id,
            )
            return False

        # Guard check — provider_post_id must be present for live mode
        # (dry-run returns provider_post_id=None with success=True).
        if not config.PUBLISH_DRY_RUN and not provider_post_id:
            logger.warning(
                "Cold-start health check (%s path): live publisher "
                "returned success=True but provider_post_id is empty; "
                "NOT setting health_check_posted_v1",
                path_label,
            )
            return False

        # Persist the success flag. UPSERT semantics in db.set_setting
        # make this safe across process restarts.
        db.set_setting("health_check_posted_v1", "1")
        self._health_check_already_published = True
        logger.info(
            "[Health Check OK] posted | path=%s | mode=%s | "
            "code_id=%s | provider_post_id=%r | text_len=%d "
            "graphemes=%d",
            path_label,
            "dry_run" if config.PUBLISH_DRY_RUN else "live",
            str(code_id_for_log) if code_id_for_log is not None else "<none>",
            provider_post_id,
            len(post_text),
            _count_graphemes(post_text),
        )
        return True


def main():
    # t_0e2812e2: bounded, non-secret startup build-identity record. Emitted
    # exactly once per process; subsequent ``run_cycle()`` calls do not
    # repeat the line. The single source of truth is
    # ``startup_identity.emit_startup_identity_once`` — it owns the field
    # allowlist, sanitization, and boundedness. We do NOT enumerate
    # environment variables, never log credentials, and never crash if
    # the documented metadata env vars are missing (the line renders
    # ``unknown`` for each missing field).
    emit_startup_identity_once(logger=logger)

    bot = CodeBot()

    # t_f8b16b11 F3: surface cold-start dependency state before the first
    # run_cycle(). The check is non-fatal — a degraded environment still
    # runs the cycle so the cycle's own fail-closed path (F2) can write
    # pipeline_runs.status='failed' with the real cause. We just want
    # operator visibility at the top of the log.
    bot.run_startup_health_check()

    # Run once immediately on start
    cycle_ok = bot.run_cycle()

    # t_205d2a14 B1: the [Health Check OK] stamp moves to AFTER the
    # first cycle returns True. If the cycle returned False (or
    # raised), we do NOT call the health check post — the cycle's
    # own pipeline_runs row carries the ground truth. This is the
    # bug Kaltsit flagged: the previous wiring logged "Cold-start
    # health check OK" on its own and never actually pushed the
    # post through the publisher.
    if cycle_ok:
        bot._post_cold_start_health_check_if_first_success()
    else:
        logger.warning(
            "First run_cycle() returned False; skipping cold-start "
            "health check post (the cycle's pipeline_runs row is "
            "the ground truth this round, not a fake OK stamp)"
        )

    # Schedule recurring cycles
    schedule.every(config.CYCLE_INTERVAL_HOURS).hours.do(bot.run_cycle)

    logger.info(
        "Scheduler started: running every %d hours", config.CYCLE_INTERVAL_HOURS,
    )

    while True:
        schedule.run_pending()
        time.sleep(60)  # check every minute


if __name__ == "__main__":
    main()