"""
R1999 Code Bot v2 — Pocket Tactics GL ``Reverse: 1999 codes`` collector.

Pocket Tactics is the GL attributable-guide source selected by the
Bahamut-replacement investigation (parent task ``t_9d3a4ba9``,
comment 322). The live page at
``https://www.pockettactics.com/reverse-1999/codes`` exposes a single
structured ``<ul>`` of active codes immediately after the anchor
phrase ``Here are all of the new Reverse: 1999 codes:``. Expired codes
live further down the page and must never enter extraction
(``collectors.pockettactics_parser`` enforces this).

The collector owns:
  * live HTTP fetch with bounded retry + fresh session
    (``collectors.retry.fetch_with_retry``, same pattern as the
    Bahamut / Fandom / Wikiru collectors);
  * deterministic parser invocation
    (``collectors.pockettactics_parser.parse_pockettactics_page``);
  * a content-hash + freshness-evidence checkpoint (the page's
    ``article:modified_time`` meta tag is the freshness anchor —
    refusing to advance on a regressed timestamp guards against a
    upstream snapshot reverting to an older build);
  * a synthetic post dict shaped like the other web collectors'
    outputs so ``main.py`` can fold Pocket Tactics rows into the
    normal Step 3 / Step 5 / Step 7 pipeline;
  * structural-drift rejection: if the parser window is empty
    (missing anchor / truncated ``</ul>``), the collector raises
    ``ValueError`` so ``main.py`` can surface
    ``pockettactics_source_unavailable`` and skip the checkpoint.

Checkpoint shape (stored in ``pipeline_checkpoints.cursor_json``)
----------------------------------------------------------------
::

    {
      "last_seen_active_codes_sha256": <sha256 hex of canonical active list>,
      "last_seen_text_sha256": <sha256 hex of compact text>,
      "last_seen_article_modified_time": "2026-07-17T11:26:11Z",
      "last_seen_url": "https://www.pockettactics.com/reverse-1999/codes",
      "last_seen_parser_row_count": 6,
      "last_seen_text_snippet": "<first 160 chars of compact text>",
    }

The six fields split cleanly into two identities:

  * **Semantic identity** —
    ``last_seen_active_codes_sha256`` carries the canonical
    active-code identity: SHA-256 hex of the sorted
    ``(code, server)`` rows the parser produced on the last
    successful cycle (see ``pockettactics_parser``).
    ``last_seen_parser_row_count`` records how many rows fed
    that hash. This identity is stable across a dynamic-only
    mutation of the live page (ad injection, share bar,
    comment region, randomised epoch) that does not touch the
    active list — the collector stays quiet (no synthetic
    post, no warning) when only this raw observation moves.

  * **Raw observation** —
    ``last_seen_text_sha256`` carries the SHA-256 hex of the
    compact text, ``last_seen_article_modified_time`` carries
    the upstream ``<meta property="article:modified_time">``
    freshness anchor, ``last_seen_url`` records the page
    observed, and ``last_seen_text_snippet`` records the
    first ``CHECKPOINT_SNIPPET_MAX_CHARS`` (160) chars of
    compact text for human/operator triage. These fields are
    the raw HTML / metadata snapshot, separate from the
    semantic identity so the two are not conflated.

The freshness anchor (``article:modified_time``) is required
for checkpoint advancement. A new cycle whose body changed
but whose ``article:modified_time`` is OLDER than the
recorded checkpoint is treated as a stale-snapshot regression
and the checkpoint does NOT advance (this prevents the
upstream from accidentally rolling back to an older build
mid-cycle).
"""

from __future__ import annotations

import hashlib
import logging
import re

import requests

import config
from collectors import pockettactics_parser as pt_parser
from collectors.retry import fetch_with_retry

logger = logging.getLogger(__name__)


# Rotating user-agents to reduce chance of being blocked by the
# Pocket Tactics CDN. The list mirrors the Fandom collector's UA
# rotation so the test suite can share the same ``monkeypatch`` hooks.
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
]


# Public Pocket Tactics page; safe to keep as default.
POCKETTACTICS_URL = config.POCKETTACTICS_URL

# ``Connection: close`` (P1b): never rely on a pooled keep-alive
# socket surviving a 6-hour cycle — see fandom_collector for the full
# rationale.
def _request_headers(user_agent: str) -> dict:
    return {
        "User-Agent": user_agent,
        "Accept-Language": "en-US,en;q=0.9",
        "Accept": "text/html,application/xhtml+xml",
        "Connection": "close",
    }


def _open_session(user_agent: str) -> requests.Session:
    s = requests.Session()
    s.headers.update(_request_headers(user_agent))
    return s


def _text_sha256(text: str) -> str:
    """Return the full SHA256 hex digest for post content."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _checkpoint_value(checkpoint: dict | None, key: str):
    """Read a checkpoint field from the new nested shape or the
    backwards-compatible flat shape."""
    if not checkpoint:
        return None
    if key in checkpoint:
        return checkpoint.get(key)
    nested = checkpoint.get("pockettactics") or checkpoint.get("POCKETTACTICS")
    if isinstance(nested, dict):
        return nested.get(key)
    return None


def _checkpoint_freshness(checkpoint: dict | None) -> str | None:
    v = _checkpoint_value(checkpoint, "last_seen_article_modified_time")
    return str(v) if v else None


def _checkpoint_sha(checkpoint: dict | None) -> str | None:
    v = _checkpoint_value(checkpoint, "last_seen_text_sha256")
    return str(v) if v else None


def _checkpoint_semantic_identity(checkpoint: dict | None) -> str | None:
    """Return the canonical active-codes ``sha256`` from the
    checkpoint, or ``None`` when absent.

    The semantic identity is the SHA-256 hex of the sorted
    ``(code, server)`` rows the parser produced on the last
    successful cycle. It is separated from the raw HTML body
    sha (``last_seen_text_sha256``) so a dynamic-only mutation of
    the page (ad injection, share bar, comment region,
    randomised epoch) does NOT change the semantic identity and
    the collector can stay quiet (no synthetic post, no warning,
    only the bounded raw observation advances).

    Legacy checkpoints (pre-``t_7e3ee621``) only carry the raw
    body sha — the semantic identity is ``None`` for those.
    """
    v = _checkpoint_value(checkpoint, "last_seen_active_codes_sha256")
    return str(v) if v else None


def _checkpoint_row_count(checkpoint: dict | None) -> int | None:
    v = _checkpoint_value(checkpoint, "last_seen_parser_row_count")
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _is_strictly_older(new: str | None, old: str | None) -> bool:
    """Return True iff ``new`` is strictly older than ``old``.

    Pocket Tactics exposes ``article:modified_time`` as an ISO
    8601 string (``YYYY-MM-DDTHH:MM:SSZ``); string comparison
    matches chronological order, so ``<`` is the right ordering
    operator for a strict-less-than test.

    Distinct from the previous ``_is_fresher`` (which used ``>``):
    "strictly older" is the only freshness state that should
    fail-closed. Equal freshness is healthy noise (when the
    semantic identity is unchanged) or a genuine semantic
    change (when the identity moved). Missing freshness values
    (``None``) are treated as "unknown" — the caller (the
    collector) decides how to handle them.
    """
    if not new or not old:
        return False
    return str(new) < str(old)


def _is_fresher(new: str | None, old: str | None) -> bool:
    """Return True iff ``new`` is strictly newer than ``old``.

    Retained for the legacy "freshness gate" snapshot that the
    collector's docstring still references; the new
    semantic-identity path uses ``_is_strictly_older`` instead
    so equal freshness is allowed (it is no longer conflated
    with a regression).

    Pocket Tactics exposes ``article:modified_time`` as an ISO
    8601 string (``YYYY-MM-DDTHH:MM:SSZ``); string comparison
    matches chronological order. ``None`` is treated as
    "unknown" — any non-``None`` new value with a missing old
    value wins (the new cycle's evidence is the best we have).
    """
    if not new:
        return False
    if not old:
        return True
    return str(new) > str(old)


class PocketTacticsCollector:
    """Fetch + parse + checkpoint the Pocket Tactics codes page."""

    def __init__(self):
        self._ua_index = 0
        self._timeout = config.POCKETTACTICS_REQUEST_TIMEOUT_SECONDS

    def _next_user_agent(self) -> str:
        ua = USER_AGENTS[self._ua_index]
        self._ua_index = (self._ua_index + 1) % len(USER_AGENTS)
        return ua

    def _fetch_page(self) -> str:
        """Fetch the live page, with retry + fresh session.

        Per the task spec, all non-2xx HTTP responses are permanent
        failures — even 5xx / 429. They propagate immediately as hard
        fails so the operator sees the issue in the next Telegram
        alert. A fresh ``requests.Session`` is opened per attempt so
        a pooled keep-alive socket from the previous cycle is never
        reused (P1b).
        """
        ua = self._next_user_agent()

        def attempt() -> str:
            session = _open_session(ua)
            try:
                resp = session.get(POCKETTACTICS_URL, timeout=self._timeout)
            finally:
                session.close()
            if resp.status_code != 200:
                # Per task spec: all non-2xx are permanent failures.
                raise requests.HTTPError(
                    f"Pocket Tactics returned status {resp.status_code}"
                )
            if not resp.text.strip():
                raise requests.HTTPError("Pocket Tactics returned empty body")
            return resp.text

        return fetch_with_retry(attempt, label="pockettactics_codes")

    def fetch_recent_posts(self, checkpoint: dict | None = None) -> tuple[list[dict], dict | None]:
        """Fetch + parse + checkpoint the active code list.

        Returns:
            (posts, checkpoint_update). ``posts`` is a single synthetic
            post shaped like the other web collectors'
            ``fetch_recent_posts`` outputs. ``checkpoint_update`` is
            ``None`` when the page is unchanged (same content sha) OR
            when the upstream regressed to an older
            ``article:modified_time``.

        Raises:
            ValueError: when the parser window is structurally drifted
                (missing anchor, truncated ``</ul>``, expired-section
                anchor before the closing tag, or any other stop that
                is not ``</ul>``). The caller (``_collect_pockettactics``
                in ``main.py``) treats this as source_unavailable.

            requests.HTTPError: when the upstream returns a non-2xx
                HTTP status. Non-network exceptions propagate too.
        """
        if not config.ENABLE_POCKETTACTICS:
            # Per-source enable flag short-circuit (t_7c3c24b1 B1).
            # Treat as healthy-empty so the cycle continues with the
            # other sources; do NOT call _fetch_page, do NOT raise,
            # do NOT append pockettactics_source_unavailable.
            logger.info("Pocket Tactics disabled by env (ENABLE_POCKETTACTICS=false)")
            return [], None

        html = self._fetch_page()

        # Compute the body sha first so a structural-drift rejection
        # does NOT advance the checkpoint (the caller relies on
        # ``update is None`` + the raised ValueError to refuse the
        # checkpoint).
        body_sha = _text_sha256(html)
        compact_text = re.sub(r"\s+", " ", html).strip()
        snippet = compact_text[: config.CHECKPOINT_SNIPPET_MAX_CHARS]

        # Run the parser. The parser raises no exceptions on drift —
        # it returns ``[]``. The collector turns that into an
        # explicit ValueError so ``main.py`` can distinguish the
        # drift from a healthy-empty result.
        rows = pt_parser.parse_pockettactics_page(
            html, source_url=POCKETTACTICS_URL,
        )
        meta = pt_parser.extract_page_metadata(html)

        if not rows:
            # Either the active anchor was missing, the list was
            # truncated, or the page re-organised its layout. Either
            # way, refuse to advance the checkpoint and surface the
            # drift as a source_unavailable tag at the call site.
            raise ValueError(
                "Pocket Tactics parser returned 0 rows (anchor_found="
                f"{meta.get('anchor_found')!r}, body_sha={body_sha[:12]}); "
                "structural drift — refusing checkpoint advance"
            )

        # Freshness gate: a strictly older ``article:modified_time``
        # means the upstream is serving an older snapshot. Don't
        # overwrite our newer evidence with the older one — this is
        # the only fail-closed pathway.
        new_freshness = meta.get("article_modified_time")
        old_freshness = _checkpoint_freshness(checkpoint)
        old_sha = _checkpoint_sha(checkpoint)
        old_semantic_id = _checkpoint_semantic_identity(checkpoint)

        # Compute the canonical semantic identity from the parsed
        # rows. This is the SHA-256 over the sorted ``(code, server)``
        # pairs — invariant under parser invocation order and source
        # reordering, so a deterministic-parser re-run on the same
        # HTML always produces the same identity (and a dynamic-only
        # mutation of the page that does not touch the active list
        # keeps the identity stable).
        new_semantic_id = pt_parser.canonical_active_codes_sha256(rows)

        # Short-circuit: body sha unchanged == nothing to do.
        # Identical content as last cycle (no dynamic noise, no
        # semantic change). Healthy-empty result; do NOT advance
        # the checkpoint.
        if old_sha == body_sha:
            logger.info(
                "Pocket Tactics unchanged (sha=%s); skipping emit",
                body_sha[:12],
            )
            return [], None

        # Fail-closed: strictly older freshness. Don't accept a
        # snapshot that is older than the recorded checkpoint.
        # Triggered by upstream rolling back to an older build
        # mid-cycle; we refuse to overwrite the persisted state
        # with stale evidence.
        if _is_strictly_older(new_freshness, old_freshness):
            logger.warning(
                "Pocket Tactics body changed but freshness regressed "
                "(old=%r new=%r); refusing checkpoint advance",
                old_freshness, new_freshness,
            )
            return [], None

        # Semantic identity is the authoritative signal once the
        # freshness gate has passed. Distinguish three cases:
        #
        #   (a) semantic identity unchanged (the prior checkpoint
        #       carries it) AND body sha changed: dynamic-only
        #       mutation. Quiet: no synthetic post, no warning.
        #       The bounded raw observation advances so an
        #       operator can inspect the live page state.
        #   (b) semantic identity changed AND body sha changed:
        #       genuine semantic change. Emit a synthetic post.
        #   (c) semantic identity unchanged at the corpus level
        #       (codes identical) but the prior checkpoint is
        #       legacy (no semantic identity stored): first
        #       cycle after an upgrade. Emit the synthetic post
        #       so the operator sees the new state.
        if old_semantic_id == new_semantic_id and old_semantic_id is not None:
            # Case (a): dynamic-only mutation. Update the bounded
            # raw observation only; do not emit a synthetic post.
            checkpoint_update = {
                "last_seen_active_codes_sha256": new_semantic_id,
                "last_seen_text_sha256": body_sha,
                "last_seen_article_modified_time": new_freshness,
                "last_seen_url": POCKETTACTICS_URL,
                "last_seen_parser_row_count": len(rows),
                "last_seen_text_snippet": snippet,
            }
            logger.info(
                "Pocket Tactics dynamic-only body change "
                "(semantic_identity unchanged=%s, raw_sha=%s); "
                "advancing bounded raw observation only, no emit",
                new_semantic_id[:12], body_sha[:12],
            )
            return [], checkpoint_update

        # Case (b) + (c): genuine semantic change OR legacy
        # first cycle. Build the synthetic post. The body sha
        # + semantic identity together form the new checkpoint.
        post_id = f"pt_{body_sha[:16]}"
        created_at = new_freshness or ""  # ISO timestamp from upstream
        raw_payload_excerpt = compact_text[: config.RAW_PAYLOAD_EXCERPT_MAX_CHARS]
        # t_a212d9d6 Fix #5: emit the FULL HTML as the synthetic
        # post's text so main.py Step 5 / resume Layer 2 can run
        # ``pockettactics_parser.parse_pockettactics_page`` against
        # the same page the collector already validated. The
        # previous shape emitted a plain-text projection of the rows
        # (``"CODE - reward\n..."``) which the deterministic parser
        # could NOT re-parse (no anchor, no ``<ul>``) — every main.py
        # re-parse returned ``[]``, the completeness guard saw the
        # missing ``rows`` against the ``_pockettactics_parser_rows``
        # hint as a divergence, and the cycle silently fell back to
        # LLM (the audit evidence: parser rows=0, LLM fired on a
        # healthy page). Emitting HTML keeps the parser-primary
        # contract honest: ``parse_pockettactics_page(html)`` returns
        # the same rows the collector just produced, so the
        # main.py re-parse matches the hint and short-circuits LLM.
        #
        # The post ``text`` field is the live page HTML; the page is
        # already bounded by ``config.RAW_PAYLOAD_EXCERPT_MAX_CHARS``
        # via ``_build_bounded_raw_json`` when ``upsert_raw_post``
        # writes it into ``raw_posts.raw_json`` — the in-memory
        # ``text`` field can carry the full HTML for re-parse without
        # inflating the DB row.
        post = {
            "id": post_id,
            "text": html,
            "created_at": created_at,
            "has_image": False,
            "is_retweet": False,
            "url": POCKETTACTICS_URL,
            "account": "PocketTactics",
            "server": "GL",
            "platform": "pockettactics_gl",
            "media_urls": [],
            "source_authority": "attributable_guide",
            "source_parent_hash": body_sha,
            "content_sha256": body_sha,
            "_pockettactics_parser_rows": len(rows),
            "_pockettactics_article_modified_time": new_freshness,
            # P2-A (audit F5): bounded raw-payload observability. The
            # full Pocket Tactics HTML is NOT persisted to the DB;
            # only the body sha + bounded excerpt + source kind, so
            # the row stays small.
            "raw_payload_sha256": body_sha,
            "raw_payload_excerpt": raw_payload_excerpt,
            "raw_source_kind": "pockettactics_html",
        }

        checkpoint_update = {
            "last_seen_active_codes_sha256": new_semantic_id,
            "last_seen_text_sha256": body_sha,
            "last_seen_article_modified_time": new_freshness,
            "last_seen_url": POCKETTACTICS_URL,
            "last_seen_parser_row_count": len(rows),
            "last_seen_text_snippet": snippet,
        }

        logger.info(
            "Pocket Tactics fetch: rows=%d freshness=%s sha=%s "
            "semantic_id=%s",
            len(rows), new_freshness, body_sha[:12],
            new_semantic_id[:12],
        )
        return [post], checkpoint_update


__all__ = [
    "PocketTacticsCollector",
    "POCKETTACTICS_URL",
]
