"""
R1999 Code Bot v2 — Wikiru JP redemption-code collector.

Collects the redemption-code page at
``https://reverse1999.wikiru.jp/?交換コード`` and emits one synthetic
``raw_posts`` row per fetch cycle (the wiki page is a single page,
not a stream of posts). The deterministic parser
(``collectors.wikiru_parser.parse_wikiru_page``) is the PRIMARY
extractor; the LLM is only consulted when the parser returns zero
rows.

Per ``docs/research_v1_improvements.md`` §主題 3 §6, the source label
for the public ``Sources:`` footer is ``JP-Wikiru`` (closed
vocabulary; see ``collectors.source_labels``).

Post shape
----------
``fetch_recent_posts`` returns the same dict shape every other
collector returns so downstream ``main.py`` Step 3 / Step 4 paths
accept it without translation:

    {
      "id": "wikiru_jp_<sha256[:12]>",         # stable per page snapshot
      "text": <full text after code-section anchor>,
      "content_sha256": <sha256 of text>,
      "created_at": <ISO UTC of fetch>,
      "has_image": False,
      "is_retweet": False,
      "url": <canonical page URL>,
      "account": "Wikiru_JP",
      "server": "JP",
      "platform": "wikiru_jp",
      "media_urls": [],
      "source_parent_hash": <sha256 of full HTML>,
      # P2-A bounded observability — same shape as Bahamut / Twitter.
      "raw_payload_sha256": <sha256 of full HTML>,
      "raw_payload_excerpt": <first RAW_PAYLOAD_EXCERPT_MAX_CHARS of text>,
      "raw_source_kind": "wikiru_jp_html",
      # t_89f6418c contract: the deterministic parser's results are
      # surfaced to the pipeline via the same ``post`` dict so main.py
      # Step 5 can short-circuit LLM extraction on a successful parse.
      # (See ``parse_recent_posts`` / ``fetch_recent_posts``.)
    }

Checkpoint shape
----------------
``fetch_recent_posts`` returns ``(posts, checkpoint_update)`` where
``checkpoint_update`` is the canonical ``last_seen_*`` dict that
``storage.pipeline_checkpoints`` expects. Wikiru only re-emits a post
when its content sha changes — the same fail-closed semantics
Bahamut uses.

Failure mode
------------
If the HTTP request fails or the parser returns zero rows AND no
LLM is configured, the collector raises ``ValueError`` with the
underlying error message. The caller (``main.py._collect_wikiru``)
is expected to log the failure, mark the source unavailable, and
fall back to other sources — same pattern as Twitter / Facebook /
Bahamut.
"""

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Optional

import requests

import config
from collectors import wikiru_parser
from collectors.retry import (
    TRANSIENT_EXCEPTIONS,
    fetch_with_retry,
)

logger = logging.getLogger(__name__)


# Key on the ``checkpoint`` dict used by ``fetch_recent_posts`` for the
# emit-gating decision. Distinct from ``last_seen_text_sha256`` (the
# raw-HTML parent sha, kept as a raw-observability / migration alias)
# so non-code-area noise (navigation, history, comments, footer) does
# NOT trigger re-emission. Only changes to the deterministic parser's
# publishable row set advance this key.
_CODE_PAYLOAD_SHA_KEY = "last_seen_code_payload_sha256"
_RAW_PARENT_SHA_KEY = "last_seen_text_sha256"


def _canonical_code_payload_sha256(rows: list[dict]) -> str:
    """Hash the deterministic-parser row set into a stable payload sha.

    Only fields that govern what the pipeline publishes are included
    (code / server / reward / expiry / expiry_format). The row list
    is sorted by ``code`` so a non-code-area edit that re-orders the
    rows in the underlying HTML still hashes identically. The
    ``ensure_ascii=False`` flag keeps CJK reward / expiry text
    readable in the JSON envelope so accidental encoding drift
    between cycle-N and cycle-N+1 surfaces as a hash mismatch
    rather than as a silent diff.

    Args:
        rows: Output of ``wikiru_parser.parse_wikiru_page``.

    Returns:
        Hex sha256 of the canonical row-set JSON.
    """
    if not rows:
        # Empty row set has a stable, distinct hash. This means a
        # page that loses its code table (parser goes from rows → 0)
        # IS detected as a payload change and re-emitted — which is
        # what the operator wants so the LLM fallback gets a chance
        # on the noise-only page.
        return _text_sha256(json.dumps([], sort_keys=True, ensure_ascii=False))
    canonical = [
        {
            "code": r.get("code", ""),
            "server": r.get("server", ""),
            "reward_description": r.get("reward_description", "") or "",
            "expiry_hint": r.get("expiry_hint", "") or "",
            "expiry_format": r.get("expiry_format", "") or "",
        }
        for r in sorted(rows, key=lambda x: x.get("code", ""))
    ]
    return _text_sha256(
        json.dumps(canonical, sort_keys=True, ensure_ascii=False)
    )


# Rotating user-agents to reduce chance of being blocked.
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
]


WIKIRU_PAGE_URL = config.WIKIRU_PAGE_URL
WIKIRU_ACCOUNT = "Wikiru_JP"


def _text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _request_headers(user_agent: str) -> dict:
    """Build the request header set.

    ``Connection: close`` is the stale-keep-alive fix (P1b): we
    never rely on a pooled connection surviving a 6-hour cycle.
    See ``fandom_collector._request_headers`` for the same pattern
    with the full rationale.
    """
    return {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "ja,en;q=0.8",
        "Connection": "close",
    }


def _open_session(user_agent: str) -> requests.Session:
    """Open a fresh ``requests.Session`` for a single fetch (P1b).

    See ``fandom_collector._open_session`` for the rationale (6-hour
    cycle, stale pooled connection → ``RemoteDisconnected``).
    """
    s = requests.Session()
    s.headers.update(_request_headers(user_agent))
    return s


def _build_synthetic_post(
    parent_html: str,
    text: str,
    page_url: str,
) -> dict:
    """Build the synthetic post dict that downstream pipeline stages consume."""
    parent_sha = _text_sha256(parent_html)
    text_sha = _text_sha256(text)
    return {
        "id": f"wikiru_jp_{text_sha[:12]}",
        "text": text,
        "content_sha256": text_sha,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "has_image": False,
        "is_retweet": False,
        "url": page_url,
        "account": WIKIRU_ACCOUNT,
        "server": "JP",
        "platform": "wikiru_jp",
        "media_urls": [],
        "source_parent_hash": parent_sha,
        # P2-A bounded observability
        "raw_payload_sha256": parent_sha,
        "raw_payload_excerpt": text[: config.RAW_PAYLOAD_EXCERPT_MAX_CHARS],
        "raw_source_kind": "wikiru_jp_html",
        # Deterministic-parser hint: 0 means "no parser rows → LLM fallback".
        # Non-zero means main.py Step 5 can short-circuit LLM extraction for
        # this post. The hint is also asserted in tests to keep the contract
        # honest — see ``tests/test_wikiru_collector.py``.
        "_wikiru_parser_rows": 0,
    }


def parse_page(html: str, page_url: str) -> list[dict]:
    """Public parser entry point — thin wrapper used by tests.

    Returns the rows produced by ``collectors.wikiru_parser.parse_wikiru_page``
    so tests can verify both the parser output and the synthetic-post
    wiring in isolation.
    """
    return wikiru_parser.parse_wikiru_page(html, source_url=page_url)


def to_extraction_results(rows: list[dict], post: dict) -> list[dict]:
    """Public shim — see ``collectors.wikiru_parser.to_extraction_results``."""
    return wikiru_parser.to_extraction_results(rows, post)


class WikiruCollector:
    """Collect the Wikiru JP redemption-code page."""

    def __init__(self):
        # NOTE: we deliberately do NOT cache a long-lived
        # ``requests.Session`` here. See ``FandomCollector.__init__``
        # and ``fandom_collector._open_session`` for the rationale
        # (6-hour cycle, stale pooled connection → ``RemoteDisconnected``).
        self._ua_index = 0
        self._timeout = config.WIKIRU_REQUEST_TIMEOUT_SECONDS
        self._page_url = config.WIKIRU_PAGE_URL

    def _next_user_agent(self) -> str:
        ua = USER_AGENTS[self._ua_index]
        self._ua_index = (self._ua_index + 1) % len(USER_AGENTS)
        return ua

    def _fetch_html(self) -> str:
        """Fetch the Wikiru redemption-code page HTML.

        Wrapped in ``fetch_with_retry`` so transient network errors
        (``ConnectionError`` / ``ReadTimeout`` / ``RemoteDisconnected``)
        get the (3s, 6s, 9s) backoff (P1a). Per the task spec, all
        non-2xx HTTP responses are permanent failures — even 5xx /
        429. They propagate immediately as hard fails.
        A fresh ``requests.Session`` is opened per attempt so a
        pooled keep-alive socket from the previous cycle is never
        reused (P1b).

        Raises ``requests.HTTPError`` on non-200 status. ``requests``
        timeouts and connection errors propagate as-is so the caller
        can record the failure mode (network vs HTTP).
        """
        ua = self._next_user_agent()

        def attempt() -> str:
            session = _open_session(ua)
            try:
                resp = session.get(self._page_url, timeout=self._timeout)
            finally:
                session.close()
            # Per the task spec, all non-2xx HTTP responses are
            # treated as permanent failures — even 5xx / 429. We
            # deliberately raise without ``response=`` so the retry
            # helper sees ``status=None`` and goes straight to its
            # permanent branch.
            if resp.status_code != 200:
                raise requests.HTTPError(
                    f"Wikiru page returned status {resp.status_code} "
                    f"for url={self._page_url}"
                )
            return resp.text

        return fetch_with_retry(attempt, label="wikiru_jp_page")

    def fetch_recent_posts(
        self, checkpoint: Optional[dict] = None
    ) -> tuple[list[dict], Optional[dict]]:
        """Fetch the Wikiru JP redemption-code page.

        t_2885a60d — the emit-gating key is now the **canonical
        code-payload sha** (the deterministic parser's row set),
        NOT the raw-HTML parent sha. Non-code-area noise (navigation,
        history tables, comment blocks, footer chrome) updates the
        raw parent sha but does NOT change the publishable row set,
        so it no longer re-emits the synthetic post and forces a
        useless LLM cycle.

        Args:
            checkpoint: Optional checkpoint dict from a previous cycle.
                May carry either or both of:
                  * ``last_seen_code_payload_sha256`` — the new emit
                    gate (canonical parser-row-set hash).
                  * ``last_seen_text_sha256`` — the raw-HTML parent
                    sha (kept as a raw-observability / migration
                    alias; no longer gates emission).
                On a checkpoint match the method returns
                ``([], None)`` so the cycle skips the LLM step.

        Returns:
            ``(posts, checkpoint_update)`` tuple.

            ``posts`` is a single-element list (one synthetic post for
            the whole page) when the canonical code payload changed,
            otherwise an empty list.

            ``checkpoint_update`` is ``None`` when nothing changed,
            otherwise a dict carrying BOTH ``last_seen_code_payload_sha256``
            (the new emit gate) AND ``last_seen_text_sha256`` (the raw
            parent sha — kept for observability and migration) plus
            ``last_seen_url`` / ``last_seen_text_snippet`` / etc.
        """
        html = self._fetch_html()
        parent_sha = _text_sha256(html)

        # Run the deterministic parser FIRST so the emit gate reflects
        # the canonical row set (not the raw HTML). When the parser
        # returns zero rows, the empty-list canonical hash is used —
        # distinct from any non-empty row set — so a page that loses
        # its code table IS detected as a payload change and re-emitted
        # (so the LLM fallback gets a chance on the noise-only page).
        rows = wikiru_parser.parse_wikiru_page(
            html, source_url=self._page_url
        )
        code_payload_sha = _canonical_code_payload_sha256(rows)

        # Migration path (Phase 2 / t_d9bb57bd):
        #
        # A checkpoint written before t_2885a60d carries ONLY
        # ``last_seen_text_sha256``. We can't compare the current
        # canonical code-payload sha against a baseline we don't
        # have, so the only safe options are:
        #
        #   * suppress if the raw parent sha matches (the easy
        #     case — a quiet page that didn't change at all);
        #   * suppress on a raw mismatch AND absorb the current
        #     canonical sha into the checkpoint so the NEXT cycle
        #     has a real baseline to compare against.
        #
        # Emitting on a raw mismatch was the legacy behaviour, but
        # it lets a non-code-area noise change (navigation, comment,
        # footer chrome, sidebar ad) cause the collector to ship a
        # synthetic post whose publishable row set may be entirely
        # unchanged from the historical baseline — which is exactly
        # the public-publish wash the audit (t_d9bb57bd) flags.
        #
        # Trade-off (explicit, per task body 方案 1): on the
        # migration cycle, any between-deploy codes are absorbed
        # into the baseline and will only surface on the cycle
        # AFTER the migration. Avoiding the wash wins.
        if checkpoint:
            prior_code_sha = checkpoint.get(_CODE_PAYLOAD_SHA_KEY)
            prior_raw_sha = checkpoint.get(_RAW_PARENT_SHA_KEY)
            if prior_code_sha:
                # Phase 2 path: canonical sha is the emit gate.
                if prior_code_sha == code_payload_sha:
                    logger.info(
                        "Wikiru JP code payload unchanged; sha=%s",
                        code_payload_sha[:12],
                    )
                    return [], None
            elif prior_raw_sha is not None:
                # Legacy raw-only migration path. Two sub-cases:
                if prior_raw_sha == parent_sha:
                    # Raw parent unchanged → safe suppress.
                    logger.info(
                        "Wikiru JP legacy raw-parent sha matches; "
                        "suppressing emit (migration path); sha=%s",
                        parent_sha[:12],
                    )
                    return [], None
                # Raw parent changed AND no canonical baseline
                # exists. Suppress the emit AND persist the
                # current canonical sha so subsequent cycles
                # gate on the canonical key. Returning a
                # checkpoint_update (rather than ``None``) is what
                # makes main.py advance the cursor — without it,
                # the legacy checkpoint would never migrate.
                logger.info(
                    "Wikiru JP legacy raw-only checkpoint with raw mismatch; "
                    "absorbing into baseline (migration), no emit; "
                    "raw=%s->%s code_payload_sha=%s",
                    prior_raw_sha[:12], parent_sha[:12],
                    code_payload_sha[:12],
                )
                return [], {
                    "last_seen_code_payload_sha256": code_payload_sha,
                    "last_seen_text_sha256": parent_sha,
                    "last_seen_url": self._page_url,
                    "last_seen_text_snippet":
                        html[: config.CHECKPOINT_SNIPPET_MAX_CHARS],
                }

        post = _build_synthetic_post(parent_html=html, text=html, page_url=self._page_url)
        post["_wikiru_parser_rows"] = len(rows)

        checkpoint_update = {
            # New emit gate (Phase 2 / t_2885a60d).
            "last_seen_code_payload_sha256": code_payload_sha,
            # Raw parent sha — kept as observability / migration alias.
            "last_seen_text_sha256": parent_sha,
            "last_seen_url": self._page_url,
            "last_seen_text_snippet": html[: config.CHECKPOINT_SNIPPET_MAX_CHARS],
        }
        logger.info(
            "Wikiru JP page changed: raw_parent_sha=%s code_payload_sha=%s parser_rows=%d",
            parent_sha[:12], code_payload_sha[:12], len(rows),
        )
        return [post], checkpoint_update


__all__ = [
    "WikiruCollector",
    "WIKIRU_PAGE_URL",
    "WIKIRU_ACCOUNT",
    "parse_page",
    "to_extraction_results",
]
