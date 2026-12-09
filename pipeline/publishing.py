"""
Pure publication eligibility gate and batch planner for unpublished codes.

Design principles:
  1. Single unified publish decision per cycle (no split resume vs Step 7 publish).
  2. Explicit eligibility gate before formatting:
       - canonical server in {TW, JP, GL} (EN -> GL; UNKNOWN rejected)
       - valid code value (supports ASCII AND pure Japanese/Chinese phrases)
       - defensive expiry re-check against UTC now
       - defensive case-insensitive (code, server) dedup within the plan
       - deterministic ordering: TW -> JP -> GL, oldest first within each server
  3. Bounded batching (default max_batches=1 per cycle):
       - primary path packs across servers into a single 300-grapheme post
       - overflow entries stay unpublished in ``deferred_ids`` / ``skipped``
         for the next cycle
       - individual codes that cannot fit in 300 graphemes even alone are
         isolated as ``unformattable`` so they never poison valid codes
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from collectors.reconcile_same_cycle import normalize_code, normalize_server
from publisher.formatter import (
    _is_likely_redeem_code,
    format_cross_server_composite_post,
)

logger = logging.getLogger("main")

CANONICAL_SERVERS: tuple[str, ...] = ("TW", "JP", "GL")
_SERVER_ORDER: dict[str, int] = {srv: idx for idx, srv in enumerate(CANONICAL_SERVERS)}

REASON_INVALID_SERVER = "invalid_or_unknown_server"
REASON_INVALID_CODE = "invalid_code_text"
REASON_EXPIRED = "expired_before_publish"
REASON_DUPLICATE_IN_PLAN = "duplicate_in_plan"
REASON_DEFERRED_OVERFLOW = "deferred_due_to_300_grapheme_limit"
REASON_UNFORMATTABLE = "unformattable_exceeds_300_graphemes"

# Backwards-compatible aliases kept for logs/tests referencing prior reason names.
REASON_CROSS_SERVER_OMITTED = REASON_DEFERRED_OVERFLOW
REASON_COMPACT_FALLBACK_OMITTED = REASON_DEFERRED_OVERFLOW
REASON_COMPACT_FORMATTER_REJECTED = REASON_UNFORMATTABLE


def _parse_utc_timestamp(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


@dataclass
class PublishPlan:
    """Structured publication plan for one batch of unpublished codes."""

    batches: list[tuple[list[int], str]] = field(default_factory=list)
    singles: list[tuple[int, str]] = field(default_factory=list)
    deferred_ids: set[int] = field(default_factory=set)
    skipped: list[dict] = field(default_factory=list)
    used_fallback: bool = False
    kept_servers: list[str] = field(default_factory=list)


def filter_publishable_entries(
    entries: list[dict],
    *,
    now_utc: datetime | None = None,
) -> tuple[list[dict], list[dict]]:
    """Filter, normalize, deduplicate, and canonically sort publish candidates.

    Returns ``(eligible, rejected)`` where every item in ``rejected`` carries
    ``{id, code, server, reason}``.
    """
    now = now_utc or datetime.now(UTC)
    eligible: list[dict] = []
    rejected: list[dict] = []
    seen_keys: set[tuple[str, str]] = set()

    for raw in entries:
        entry_id = raw.get("id")
        code_raw = str(raw.get("code") or "").strip()
        server_norm = normalize_server(str(raw.get("server") or ""))

        if server_norm not in _SERVER_ORDER:
            rejected.append({
                "id": entry_id,
                "code": code_raw,
                "server": server_norm,
                "reason": REASON_INVALID_SERVER,
            })
            continue

        if not _is_likely_redeem_code(code_raw):
            rejected.append({
                "id": entry_id,
                "code": code_raw,
                "server": server_norm,
                "reason": REASON_INVALID_CODE,
            })
            continue

        expiry_dt = _parse_utc_timestamp(raw.get("expiry_parsed"))
        if expiry_dt is not None and expiry_dt <= now:
            rejected.append({
                "id": entry_id,
                "code": code_raw,
                "server": server_norm,
                "reason": REASON_EXPIRED,
            })
            continue

        dedup_key = (normalize_code(code_raw), server_norm)
        if dedup_key in seen_keys:
            rejected.append({
                "id": entry_id,
                "code": code_raw,
                "server": server_norm,
                "reason": REASON_DUPLICATE_IN_PLAN,
            })
            continue
        seen_keys.add(dedup_key)

        normalized = dict(raw)
        normalized["code"] = code_raw
        normalized["server"] = server_norm
        eligible.append(normalized)

    eligible.sort(
        key=lambda e: (
            _SERVER_ORDER.get(e["server"], 99),
            str(e.get("extracted_at") or ""),
            int(e.get("id") or 0),
        )
    )
    return eligible, rejected


def build_publish_plan(
    entries: list[dict],
    *,
    max_batches: int = 1,
    now_utc: datetime | None = None,
) -> PublishPlan:
    """Plan Bluesky composite post(s) for ``entries``.

    Every input entry ends up in exactly one of:
      * ``plan.batches`` (scheduled to publish now)
      * ``plan.deferred_ids`` + ``plan.skipped`` (overflow -> retry next cycle)
      * ``plan.skipped`` (invalid / expired / duplicate / unformattable)
    """
    plan = PublishPlan()
    if not entries:
        return plan

    eligible, rejected = filter_publishable_entries(entries, now_utc=now_utc)
    plan.skipped.extend(rejected)
    if not eligible:
        return plan

    remaining = list(eligible)
    batch_limit = max(1, int(max_batches))

    while remaining and len(plan.batches) < batch_limit:
        text, kept, per_server = format_cross_server_composite_post(remaining)
        if text is not None and kept:
            kept_ids = [e["id"] for e in kept]
            kept_id_set = set(kept_ids)
            plan.batches.append((kept_ids, text))
            for srv in per_server:
                if srv not in plan.kept_servers:
                    plan.kept_servers.append(srv)
            remaining = [e for e in remaining if e["id"] not in kept_id_set]
            continue

        # Cross-server composite returned None: isolate any entry that cannot
        # fit even by itself so one malformed item never blocks valid codes.
        plan.used_fallback = True
        formattable: list[dict] = []
        for e in remaining:
            single_text, single_kept, _ = format_cross_server_composite_post([e])
            if single_text is not None and single_kept:
                formattable.append(e)
            else:
                plan.skipped.append({
                    "id": e.get("id"),
                    "code": e.get("code"),
                    "server": e.get("server", "UNKNOWN"),
                    "reason": REASON_UNFORMATTABLE,
                })

        if not formattable:
            remaining = []
            break

        # Retry formatting with only formattable entries; if still None (e.g.
        # multi-server header overhead), emit per-server groups up to batch_limit.
        text, kept, per_server = format_cross_server_composite_post(formattable)
        if text is not None and kept:
            kept_ids = [e["id"] for e in kept]
            kept_id_set = set(kept_ids)
            plan.batches.append((kept_ids, text))
            for srv in per_server:
                if srv not in plan.kept_servers:
                    plan.kept_servers.append(srv)
            remaining = [e for e in formattable if e["id"] not in kept_id_set]
            continue

        # Per-server fallback when combined multi-server overhead exceeds budget.
        next_remaining: list[dict] = []
        by_server: dict[str, list[dict]] = {}
        for e in formattable:
            by_server.setdefault(e["server"], []).append(e)
        for srv_key, srv_entries in by_server.items():
            if len(plan.batches) >= batch_limit:
                next_remaining.extend(srv_entries)
                continue
            srv_text, srv_kept, _ = format_cross_server_composite_post(srv_entries)
            if srv_text is not None and srv_kept:
                srv_ids = [e["id"] for e in srv_kept]
                srv_id_set = set(srv_ids)
                plan.batches.append((srv_ids, srv_text))
                if srv_key not in plan.kept_servers:
                    plan.kept_servers.append(srv_key)
                next_remaining.extend(e for e in srv_entries if e["id"] not in srv_id_set)
            else:
                for e in srv_entries:
                    plan.skipped.append({
                        "id": e.get("id"),
                        "code": e.get("code"),
                        "server": srv_key,
                        "reason": REASON_UNFORMATTABLE,
                    })
        remaining = next_remaining
        break

    # Anything left over after reaching batch_limit is deferred to next cycle.
    for e in remaining:
        plan.deferred_ids.add(e["id"])
        plan.skipped.append({
            "id": e.get("id"),
            "code": e.get("code"),
            "server": e.get("server", "UNKNOWN"),
            "reason": REASON_DEFERRED_OVERFLOW,
        })

    return plan


__all__ = [
    "CANONICAL_SERVERS",
    "PublishPlan",
    "REASON_INVALID_SERVER",
    "REASON_INVALID_CODE",
    "REASON_EXPIRED",
    "REASON_DUPLICATE_IN_PLAN",
    "REASON_DEFERRED_OVERFLOW",
    "REASON_UNFORMATTABLE",
    "REASON_CROSS_SERVER_OMITTED",
    "REASON_COMPACT_FALLBACK_OMITTED",
    "REASON_COMPACT_FORMATTER_REJECTED",
    "filter_publishable_entries",
    "build_publish_plan",
]
