"""
Pure publication planner for unpublished code entries.

Refactor ticket "Unify fresh and resume publication planning": fresh
Step 7 and resume Layer 3 used to carry two parallel publication
planning flows (cross-server composite, 300-grapheme overflow, fallback
selection, omitted/deferred tracking). This module owns the formatter
decisions and returns a :class:`PublishPlan`; ``main.py`` keeps the
runtime publisher calls, metrics ownership, and the fresh/resume
scheduling semantics.

Planner contract:

* pure-ish: no DB, no Bluesky, no metrics, no ``CodeBot``;
  deterministic input -> output
* every input entry ends up in exactly one of: planned batch,
  ``deferred_ids`` / ``skipped`` (never silently dropped)
* cross-server composite is the primary path; when it produces no
  payload at all, fall back to per-server compact composite groups
* omitted entries are always structured with a stable reason string
"""

import logging
from dataclasses import dataclass, field

from publisher.formatter import format_cross_server_composite_post

logger = logging.getLogger("main")

REASON_CROSS_SERVER_OMITTED = "cross_server_omitted_due_to_300_graphemes"
REASON_COMPACT_FALLBACK_OMITTED = "compact_fallback_omitted_due_to_300_graphemes"
REASON_COMPACT_FORMATTER_REJECTED = "compact_formatter_rejected_in_fallback"


@dataclass
class PublishPlan:
    """Structured publication plan for one batch of unpublished codes."""

    batches: list[tuple[list[int], str]] = field(default_factory=list)
    singles: list[tuple[int, str]] = field(default_factory=list)
    deferred_ids: set[int] = field(default_factory=set)
    skipped: list[dict] = field(default_factory=list)
    # True when the cross-server composite produced no payload and the
    # per-server compact fallback path was used.
    used_fallback: bool = False
    # Server keys kept by the cross-server composite (formatter-reported,
    # insertion order). Empty when used_fallback.
    kept_servers: list[str] = field(default_factory=list)


def build_publish_plan(entries: list[dict]) -> PublishPlan:
    """Plan how ``entries`` should be published.

    Primary path: one cross-server composite post. Entries trimmed by
    the 300-grapheme budget flow to ``deferred_ids`` / ``skipped`` with
    :data:`REASON_CROSS_SERVER_OMITTED`.

    Fallback path (cross-server produced no payload at all): group by
    server and run the same compact formatter per server group.
    Rejected groups / trimmed entries flow to ``skipped`` with
    :data:`REASON_COMPACT_FORMATTER_REJECTED` /
    :data:`REASON_COMPACT_FALLBACK_OMITTED`.

    ``singles`` is always empty on the current product path — the v1.0
    compact skeleton applies even to single-code groups (t_ceabcaf6),
    so the legacy per-code format is not used.
    """
    plan = PublishPlan()
    if not entries:
        return plan

    cross_text, cross_kept, cross_per_server = format_cross_server_composite_post(
        entries,
        hashtag_set_index=0,
    )
    if cross_text is not None and cross_kept:
        all_kept_ids = [e["id"] for e in cross_kept]
        plan.batches = [(all_kept_ids, cross_text)]
        plan.kept_servers = list(cross_per_server.keys())
        omitted = [e for e in entries if e["id"] not in all_kept_ids]
        for e in omitted:
            plan.deferred_ids.add(e["id"])
            plan.skipped.append({
                "id": e.get("id"),
                "code": e.get("code"),
                "server": e.get("server", "UNKNOWN"),
                "reason": REASON_CROSS_SERVER_OMITTED,
            })
        return plan

    # Fallback: per-server compact composite (t_ceabcaf6 — no legacy
    # single-code format path).
    plan.used_fallback = True
    by_server: dict[str, list[dict]] = {}
    for e in entries:
        srv = str(e.get("server", "")).upper() or "UNKNOWN"
        by_server.setdefault(srv, []).append(e)
    for srv_key, server_entries in by_server.items():
        srv_text, srv_kept, _ps = format_cross_server_composite_post(
            server_entries,
        )
        if srv_text is None or not srv_kept:
            for e in server_entries:
                plan.deferred_ids.add(e["id"])
                plan.skipped.append({
                    "id": e.get("id"),
                    "code": e.get("code"),
                    "server": srv_key,
                    "reason": REASON_COMPACT_FORMATTER_REJECTED,
                })
            continue
        srv_ids = [e["id"] for e in srv_kept]
        srv_kept_id_set = set(srv_ids)
        plan.batches.append((srv_ids, srv_text))
        for e in server_entries:
            if e["id"] not in srv_kept_id_set:
                plan.deferred_ids.add(e["id"])
                plan.skipped.append({
                    "id": e.get("id"),
                    "code": e.get("code"),
                    "server": srv_key,
                    "reason": REASON_COMPACT_FALLBACK_OMITTED,
                })
    return plan
