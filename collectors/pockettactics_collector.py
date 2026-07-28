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
      "last_seen_text_sha256": <sha256 hex of compact text>,
      "last_seen_article_modified_time": "2026-07-17T11:26:11Z",
      "last_seen_url": "https://www.pockettactics.com/reverse-1999/codes",
      "last_seen_parser_row_count": 6,
      "last_seen_text_snippet": "<first 160 chars of compact text>",
    }

The freshness anchor (``article:modified_time``) is required for
checkpoint advancement. A new cycle whose body changed but whose
``article:modified_time`` is OLDER than the recorded checkpoint is
treated as a stale-snapshot regression and the checkpoint does NOT
advance (this prevents the upstream from accidentally rolling back
to an older build mid-cycle).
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


def _checkpoint_row_count(checkpoint: dict | None) -> int | None:
    v = _checkpoint_value(checkpoint, "last_seen_parser_row_count")
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _is_fresher(new: str | None, old: str | None) -> bool:
    """Return True iff ``new`` is strictly newer than ``old``.

    Pocket Tactics exposes ``article:modified_time`` as an ISO 8601
    string (``YYYY-MM-DDTHH:MM:SSZ``); string comparison matches
    chronological order, so a simple ``>`` is the right ordering
    operator. None values are treated as "unknown" — any new value
    that is non-None wins (the upstream gave us something; the old
    cycle had no record).
    """
    if not new:
        return False
    if not old:
        # Old checkpoint had no freshness evidence (e.g. legacy
        # deployment): the new cycle's value is the best we have,
        # so accept it as a fresher anchor.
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

        # Freshness gate: a regressed article:modified_time means the
        # upstream is serving an older snapshot. Don't overwrite our
        # newer evidence with the older one.
        new_freshness = meta.get("article_modified_time")
        old_freshness = _checkpoint_freshness(checkpoint)
        old_sha = _checkpoint_sha(checkpoint)

        if old_sha == body_sha:
            # No change — same content as last cycle. Healthy-empty
            # result; do NOT advance the checkpoint.
            logger.info(
                "Pocket Tactics unchanged (sha=%s); skipping emit",
                body_sha[:12],
            )
            return [], None

        if not _is_fresher(new_freshness, old_freshness):
            # Body changed but freshness regressed. Treat as stale
            # snapshot. Refuse to advance the checkpoint; emit no
            # posts this cycle.
            logger.warning(
                "Pocket Tactics body changed but freshness regressed "
                "(old=%r new=%r); refusing checkpoint advance",
                old_freshness, new_freshness,
            )
            return [], None

        # Build the synthetic post.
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
            "last_seen_text_sha256": body_sha,
            "last_seen_article_modified_time": new_freshness,
            "last_seen_url": POCKETTACTICS_URL,
            "last_seen_parser_row_count": len(rows),
            "last_seen_text_snippet": snippet,
        }

        logger.info(
            "Pocket Tactics fetch: rows=%d freshness=%s sha=%s",
            len(rows), new_freshness, body_sha[:12],
        )
        return [post], checkpoint_update


__all__ = [
    "PocketTacticsCollector",
    "POCKETTACTICS_URL",
]
