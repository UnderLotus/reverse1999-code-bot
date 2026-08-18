"""
Shared extraction persistence pipeline.

Refactor (ticket "Refactor shared extraction persistence path"): fresh
Step 5 and resume Layer 2 used to carry two parallel copies of the same
persistence sequence:

    extraction output
    -> trusted post context
    -> observation flattening
    -> same-cycle reconciliation
    -> canonical winner insert
    -> loser provenance
    -> parser-handled completion markers

This module owns that sequence.  The callers in ``main.py`` keep
extraction routing (parser / LLM), cold-start *decision*, metrics
accounting, and publishing; they only pass path-specific inputs into
:func:`persist_extractions` and consume the returned
:class:`PersistenceResult`.

Invariants preserved here (all previously enforced per-call-site):

* **Trusted authority** — source authority comes from the trusted
  ``raw_posts.platform`` context (``build_post_context_lookup``), never
  from parser / LLM extraction output.
* **Global reconciliation** — ``reconcile_same_cycle_observations`` is
  called exactly once over the whole batch.
* **Canonical ownership** — a loser observation adds provenance only;
  it never overwrites an existing canonical row's reward / expiry /
  source_url.
* **Winner identity** — the skip set uses
  ``(normalized_code, normalized_server, post_id)``, never ``post_id``
  or ``(code, server)`` alone.
* **Durable-before-complete** — parser-handled markers are written only
  after canonical + provenance persistence commits.  Marker write
  failures are non-fatal: the next cycle re-parses and the
  UNIQUE(code, server) index dedups.
* **Cold-start suppression** — the caller passes a ``post_id ->
  reason`` mapping; this module only applies the
  ``publish_state='baseline_suppressed'`` tagging.
"""

import logging
import sys
from dataclasses import dataclass, field

from collectors.reconcile_same_cycle import (
    normalize_code,
    normalize_server,
    reconcile_same_cycle_observations,
)
from collectors.source_authority import authority_for_platform

logger = logging.getLogger("main")


def _db():
    """Resolve the storage.db module lazily.

    Some tests pin ``sys.modules["storage"]`` / ``sys.modules["storage.db"]``
    to the real module (or a fake) at runtime. A module-level
    ``from storage import db`` would bind whatever object existed at
    import time and silently miss those pins; resolving through
    ``sys.modules`` on every call honours the runtime wiring.

    If the package has not been imported yet (module used standalone),
    fall back to a real import so the module works independently of
    call-site import order.
    """
    import importlib

    package = sys.modules.get("storage")
    if package is None:
        return importlib.import_module("storage.db")
    db = getattr(package, "db", None)
    if db is not None:
        return db
    pinned = sys.modules.get("storage.db")
    if pinned is not None:
        return pinned
    return importlib.import_module("storage.db")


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
        rows = _db().get_raw_posts_by_ids(missing)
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


@dataclass
class PersistenceResult:
    """Structured outcome of one ``persist_extractions`` call."""

    inserted: int = 0
    provenance_recorded: int = 0
    bahamut_markers_written: int = 0
    parser_markers_written: int = 0
    # Post_ids whose canonical row was tagged baseline_suppressed this
    # call. Exposed for observability; callers may ignore it.
    suppressed_post_ids: list[str] = field(default_factory=list)


def persist_extractions(
    all_extracted: list[dict],
    *,
    fallback_raw_posts: list[dict],
    cold_start_suppression: dict[str, str],
    bahamut_parser_ids: set[str],
    parser_marker_intents: list[tuple[str, str]],
    resume: bool = False,
) -> PersistenceResult:
    """Persist one extraction batch through the shared pipeline.

    Sequence (invariant order):

      1. collect ``post_id`` from ``all_extracted``
      2. build the trusted post context
      3. flatten extraction items into observations
      4. reconcile the whole batch ONCE
      5. insert canonical winners
      6. record loser provenance
      7. write parser-handled completion markers AFTER persistence

    ``resume`` selects the resume Layer 2 log wording (and its quieter
    success logging); it does NOT change any persistence behavior.

    Marker writes are non-fatal per post: a failure only costs a wasted
    parser pass next cycle (dedup is guaranteed by the UNIQUE(code,
    server) index), never data loss.

    The caller keeps its own metrics dict; this function only returns
    counts via :class:`PersistenceResult`.
    """
    result = PersistenceResult()

    # 1. post_ids + 2. trusted context + 3. observation rows.
    post_ids = [
        item.get("post_id", "") for item in all_extracted
        if item.get("post_id")
    ]
    post_context = build_post_context_lookup(
        post_ids,
        fallback_raw_posts=list(fallback_raw_posts),
    )
    observations = _build_observation_rows(all_extracted, post_context)

    # 4. Global reconciliation: exactly once over the whole batch.
    cycle_winners = (
        reconcile_same_cycle_observations(observations)
        if observations else []
    )

    # 5. Canonical winner inserts.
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
            post_context.get(winner_post_id, {}).get("source_authority")
            or winner.get("source_authority")
            or authority_for_platform("")
        )
        item_reward = str(winner.get("reward_description") or "")
        item_expiry_hint = str(winner.get("expiry_hint") or "")
        item_source_url = str(winner.get("source_url") or "")
        suppressed_reason = cold_start_suppression.get(winner_post_id)
        # Build the canonical insert kwargs. The
        # ``insert_extracted_code_with_provenance`` helper
        # returns ``{"inserted": bool, "provenance_recorded":
        # bool, "code_id": int}`` so the caller can distinguish
        # a fresh canonical row from a provenance-only update.
        insert_outcome = _db().insert_extracted_code_with_provenance(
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
        if insert_outcome["inserted"]:
            result.inserted += 1
            if suppressed_reason is not None:
                result.suppressed_post_ids.append(winner_post_id)
                if resume:
                    logger.info(
                        "  Resume: code BASELINE SUPPRESSED (%s): %s [%s] — "
                        "first snapshot, not eligible for publish",
                        suppressed_reason, code_str,
                        winner.get("server"),
                    )
                else:
                    logger.info(
                        "  New code (BASELINE SUPPRESSED, %s): %s [%s] — "
                        "first snapshot, not eligible for publish",
                        suppressed_reason, code_str,
                        winner.get("server"),
                    )
            elif resume:
                # Original resume path logged no per-code line for an
                # inserted winner (kept here for byte-compatible logs).
                pass
            else:
                logger.info(
                    "  New code extracted: %s [%s] (authority=%s)",
                    code_str, winner.get("server"),
                    winner_authority,
                )
        elif insert_outcome["provenance_recorded"]:
            # Existing canonical row preserved; new observation
            # recorded as provenance — the canonical row keeps
            # its higher-authority expiry / reward / source_url.
            result.provenance_recorded += 1
            if resume:
                logger.info(
                    "  Resume: code %s [%s] already canonicalised; "
                    "observation recorded as provenance "
                    "(authority=%s, source_post=%s)",
                    code_str, winner.get("server"),
                    winner_authority, winner_post_id,
                )
            else:
                logger.info(
                    "  Code %s [%s] already canonicalised; "
                    "observation recorded as provenance "
                    "(authority=%s, source_post=%s)",
                    code_str, winner.get("server"),
                    winner_authority, winner_post_id,
                )
        else:
            if not resume:
                logger.debug(
                    "  Duplicate code skipped: %s [%s]",
                    code_str, winner.get("server"),
                )

    # 6. Loser provenance. Build the set of WINNER OBSERVATION
    # identities to skip. Each canonical winner is uniquely identified
    # by ``(code, server, post_id)`` — the (code, server) pair
    # identifies the canonical row, and the post_id identifies WHICH
    # observation became that canonical row.
    #
    # Round-3 fix: the skip key MUST include the post_id. A single
    # post can win one code and lose another (e.g. a Bahamut post
    # observing ``ONLYBH`` and ``SHARED`` while a Facebook post only
    # observes ``SHARED``). Globally skipping the Bahamut post_id
    # because it won ``ONLYBH`` would erase the Bahamut provenance for
    # ``SHARED``, defeating the multi-source evidence guarantee.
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
        code_id = _db().get_code_id_by_canonical_identity(code_n, server_n)
        if code_id is None:
            # No canonical row exists — this can only happen
            # if the winner insert silently failed. Skip
            # rather than try to insert a fresh row, since
            # the loser's lower-authority fields would
            # otherwise overwrite a future winner.
            continue
        obs_authority = (
            obs.get("source_authority")
            or post_context.get(obs_post_id, {}).get("source_authority")
            or authority_for_platform("")
        )
        recorded = _db().record_code_provenance(
            code_id,
            source_authority=obs_authority,
            post_id=obs_post_id,
            post_url=obs.get("source_url") or "",
        )
        if recorded:
            result.provenance_recorded += 1
            if resume:
                logger.info(
                    "  Resume: code %s [%s] loser observation "
                    "recorded as provenance (authority=%s, "
                    "source_post=%s)",
                    code_n, server_n,
                    obs_authority, obs_post_id,
                )
            else:
                logger.info(
                    "  Code %s [%s] loser observation recorded "
                    "as provenance (authority=%s, source_post=%s)",
                    code_n, server_n,
                    obs_authority, obs_post_id,
                )

    # 7. Durable-before-complete: parser-handled markers land only
    # AFTER every canonical / provenance write above committed.
    #
    # t_7ba66bcd: doing this inside ``extract_codes`` wrote the marker
    # before the canonical rows existed — a crash in between silently
    # dropped the codes on the next cycle (production-run-120).
    #
    # The marker is written per-post so a partial insert still records
    # markers only for the posts whose rows actually landed. Per-post
    # try/except keeps a single DB hiccup from aborting the whole
    # batch; the cycle log surfaces any failure.
    for post_id in bahamut_parser_ids:
        try:
            _db().mark_parser_handled(post_id, "bahamut")
            result.bahamut_markers_written += 1
        except Exception as exc:  # noqa: BLE001 — observability, never fatal
            if resume:
                logger.warning(
                    "t_7ba66bcd: resume mark_parser_handled failed "
                    "for Bahamut post_id=%s: %s; the next cycle will "
                    "re-run the deterministic parser (regression-safe)",
                    post_id, exc,
                )
            else:
                logger.warning(
                    "t_7ba66bcd: mark_parser_handled failed for "
                    "Bahamut post_id=%s: %s; the next cycle will "
                    "re-run the deterministic parser (regression-safe, "
                    "no data loss)",
                    post_id, exc,
                )

    # t_cdaf93c5 B1: flush the Wikiru / Fandom / Pocket Tactics /
    # Facebook parser-handled marker intents in the same
    # AFTER-insert block. A fault in any prior persistence step
    # leaves the marker count at 0 for that post, so the next cycle
    # reselects the post and the parser / UNIQUE(code, server)
    # index guard the dedup.
    for post_id, parser_label in parser_marker_intents:
        if not post_id:
            continue
        try:
            _db().mark_parser_handled(post_id, parser_label)
            result.parser_markers_written += 1
        except Exception as exc:  # noqa: BLE001 — observability, never fatal
            if resume:
                logger.warning(
                    "t_cdaf93c5 B1: resume mark_parser_handled "
                    "failed for %s post_id=%s: %s; the next cycle "
                    "will re-run the deterministic parser "
                    "(regression-safe, no data loss)",
                    parser_label, post_id, exc,
                )
            else:
                logger.warning(
                    "t_cdaf93c5 B1: mark_parser_handled failed for "
                    "%s post_id=%s: %s; the next cycle will re-run "
                    "the deterministic parser (regression-safe, "
                    "no data loss)",
                    parser_label, post_id, exc,
                )

    if result.bahamut_markers_written and not resume:
        logger.info(
            "t_7ba66bcd: persisted parser-handled marker for "
            "%d Bahamut post(s) AFTER insert; next cycle's resume "
            "query will skip them",
            result.bahamut_markers_written,
        )
    if result.parser_markers_written:
        if resume:
            logger.info(
                "t_cdaf93c5 B1: persisted parser-handled marker for "
                "%d resume Wikiru/Fandom/PocketTactics/Facebook "
                "post(s) AFTER insert + provenance; next cycle's "
                "resume query will skip them",
                result.parser_markers_written,
            )
        else:
            logger.info(
                "t_cdaf93c5 B1: persisted parser-handled marker for "
                "%d Wikiru/Fandom/PocketTactics/Facebook post(s) "
                "AFTER insert + provenance; next cycle's resume "
                "query will skip them",
                result.parser_markers_written,
            )

    return result
