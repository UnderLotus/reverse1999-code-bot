"""
R1999 Code Bot v2 — Fandom GL ``Promotional_Code`` collector.

Collects the Fandom wiki page at
``https://reverse1999.fandom.com/wiki/Promotional_Code`` and emits
one synthetic ``raw_posts`` row per fetch cycle. The deterministic
parser (``collectors.fandom_parser.parse_fandom_page``) is the
PRIMARY extractor — the LLM is only consulted when the parser
returns zero active rows.

Per ``docs/research_v1_improvements.md`` §主題 3 §6, the source label
for the public ``Sources:`` footer is ``GL-Fandom`` (closed
vocabulary; see ``collectors.source_labels``).

Per the task body contract:

  > 有 collector/parser 測試覆蓋 Fandom GL fixture，能區分 active/current
  > 與 expired，過期碼不進 publish queue 或不標為可發布。

The collector therefore surfaces two counts on the synthetic post:

  * ``_fandom_active_rows`` — number of currently-valid code rows.
  * ``_fandom_expired_rows`` — number of expired code rows.

Both are exposed via the same ``post`` dict the pipeline reads, so
the storage layer / formatter can refuse to publish expired rows.
The deterministic parser keeps expired rows in its output for audit
purposes; ``to_extraction_results(..., include_expired=False)``
filters them out at the publish boundary.

Transport (t_b2c7f688 P0 + P1a + P1b)
--------------------------------------
The desktop page URL is rate-limited / Cloudflare-challenged (HTTP
403). As of t_b2c7f688 the collector fetches the page via the
MediaWiki ``action=parse`` API endpoint (``config.FANDOM_GL_API_URL``)
and feeds ``parse.text['*']`` (the rendered page HTML) into the
existing ``parse_fandom_page`` parser. The desktop URL is kept as a
fallback — when the API call returns non-2xx or the JSON is
malformed, the collector falls back to fetching the desktop URL
with the same parser. The desktop path is best-effort: a Cloudflare
403 on the desktop page is treated as a hard fail because we do not
expect it to be stable.

The fetch layer also gets:

  * **Retry + backoff** (``P1a``): transient network errors
    (``ConnectionError`` / ``ReadTimeout`` / ``RemoteDisconnected``)
    are retried up to ``config.WEB_COLLECTOR_RETRY_MAX_ATTEMPTS``
    times with the ``(3s, 6s, 9s)`` backoff schedule. All non-2xx
    HTTP responses (including 429 / 5xx) are treated as permanent
    failures and propagate immediately — they are caught by the
    desktop-URL fallback below, not retried.
    404, malformed JSON, parser errors) propagate immediately.
  * **Stale-keep-alive fix** (``P1b``): every fetch opens a fresh
    ``requests.Session`` and forces ``Connection: close``. With the
    6-hour cycle, a long-lived pooled connection has a high chance
    of being silently closed by an upstream gateway or NAT between
    cycles — reusing it yields ``RemoteDisconnected`` on the next
    cycle. Trading a few milliseconds of TCP handshake for
    predictable behaviour every cycle is the right call.

Post shape
----------
``fetch_recent_posts`` returns the same dict shape every other
collector returns so downstream ``main.py`` Step 3 / Step 4 paths
accept it without translation:

    {
      "id": "fandom_gl_<sha256[:12]>",
      "text": <full HTML / body text>,
      "content_sha256": <sha256 of text>,
      "created_at": <ISO UTC of fetch>,
      "has_image": False,
      "is_retweet": False,
      "url": <canonical Fandom page URL>,
      "account": "Fandom_GL",
      "server": "GL",
      "platform": "fandom_gl",
      "media_urls": [],
      "source_parent_hash": <sha256 of full HTML>,
      # P2-A bounded observability — same shape as Bahamut / Wikiru.
      "raw_payload_sha256": <sha256 of full HTML>,
      "raw_payload_excerpt": <first RAW_PAYLOAD_EXCERPT_MAX_CHARS of text>,
      "raw_source_kind": "fandom_gl_html",
      # t_89f6418c contract: parser row counts are surfaced so main.py
      # Step 5 / Step 6 can decide whether to LLM-fallback and whether
      # to suppress expired rows.
      "_fandom_active_rows": <int>,
      "_fandom_expired_rows": <int>,
    }
"""

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Optional

import requests

import config
from collectors import fandom_parser
from collectors.retry import (
    TRANSIENT_EXCEPTIONS,
    fetch_with_retry,
)

logger = logging.getLogger(__name__)


# Key on the ``checkpoint`` dict used by ``fetch_recent_posts`` for the
# emit-gating decision. Distinct from ``last_seen_text_sha256`` (the
# raw-API/desktop-HTML parent sha, kept as a raw-observability /
# migration alias) so non-code-area noise (Fandom ads, side nav,
# footer chrome, recent-edits panels) does NOT trigger re-emission.
# Only changes to the publishable code row set advance this key.
_CODE_PAYLOAD_SHA_KEY = "last_seen_code_payload_sha256"
_RAW_PARENT_SHA_KEY = "last_seen_text_sha256"


def _canonical_code_payload_sha256(rows: list[dict]) -> str:
    """Hash the deterministic-parser's publishable row set into a
    stable payload sha.

    Only **active / publishable** rows contribute to the hash — rows
    whose ``status`` is ``"expired"`` are excluded. This is the
    Fandom-specific invariant called out in the Phase 2 task body:

      > expired row 的狀態變化若不影響 publishable code set，不能洗版

    The wiki edits that flip a row from ``active`` to ``expired``
    after the expiry date pass MUST NOT re-emit the synthetic post,
    because no new code is going to the publish queue — the
    formatter / storage layer already drops expired rows at the
    publish boundary (see ``to_extraction_results(include_expired=
    False)``).

    The row list is sorted by ``code`` so non-code-area edits that
    re-order rows in the underlying HTML still hash identically.
    ``ensure_ascii=False`` keeps any non-ASCII reward / expiry text
    readable in the JSON envelope so encoding drift surfaces as a
    hash mismatch rather than a silent diff.

    Args:
        rows: Output of ``fandom_parser.parse_fandom_page``.

    Returns:
        Hex sha256 of the canonical active-row-set JSON.
    """
    publishable = [
        r for r in rows if (r.get("status") or "active") != "expired"
    ]
    if not publishable:
        return _text_sha256(json.dumps([], sort_keys=True, ensure_ascii=False))
    canonical = [
        {
            "code": r.get("code", ""),
            "server": r.get("server", ""),
            "reward_description": r.get("reward_description", "") or "",
            "expiry_hint": r.get("expiry_hint", "") or "",
            "expiry_format": r.get("expiry_format", "") or "",
        }
        for r in sorted(publishable, key=lambda x: x.get("code", ""))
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


FANDOM_GL_PAGE_URL = config.FANDOM_GL_PAGE_URL
FANDOM_GL_API_URL = config.FANDOM_GL_API_URL
FANDOM_GL_ACCOUNT = "Fandom_GL"


def _text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _request_headers(user_agent: str) -> dict:
    """Build the request header set.

    ``Connection: close`` is the stale-keep-alive fix (P1b): we never
    rely on a pooled connection surviving a 6-hour cycle, so we
    tell the upstream (and urllib3) to tear it down after every
    response. This is independent of the fresh-per-fetch ``Session``
    belt in ``_open_session`` — both layers are required to make
    ``RemoteDisconnected`` impossible across cycles.
    """
    return {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "Connection": "close",
    }


def _open_session(user_agent: str) -> requests.Session:
    """Open a brand-new ``requests.Session`` for a single fetch (P1b).

    Each ``fetch_recent_posts`` call gets its own session so the
    pooled connection from the previous cycle (which may have been
    silently closed by an upstream gateway or NAT during the 6-hour
    idle) is never reused. The session is closed explicitly after
    the fetch in ``_fetch_*`` so we do not leak the TCP socket into
    interpreter shutdown.
    """
    s = requests.Session()
    s.headers.update(_request_headers(user_agent))
    return s


def _build_synthetic_post(
    parent_html: str,
    text: str,
    page_url: str,
    active_rows: int,
    expired_rows: int,
) -> dict:
    parent_sha = _text_sha256(parent_html)
    text_sha = _text_sha256(text)
    return {
        "id": f"fandom_gl_{text_sha[:12]}",
        "text": text,
        "content_sha256": text_sha,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "has_image": False,
        "is_retweet": False,
        "url": page_url,
        "account": FANDOM_GL_ACCOUNT,
        "server": "GL",
        "platform": "fandom_gl",
        "media_urls": [],
        "source_parent_hash": parent_sha,
        # P2-A bounded observability
        "raw_payload_sha256": parent_sha,
        "raw_payload_excerpt": text[: config.RAW_PAYLOAD_EXCERPT_MAX_CHARS],
        "raw_source_kind": "fandom_gl_html",
        # t_89f6418c contract: row counts surfaced to main.py
        "_fandom_active_rows": active_rows,
        "_fandom_expired_rows": expired_rows,
    }


def parse_page(html: str, page_url: str) -> list[dict]:
    """Public parser entry point — thin wrapper used by tests."""
    return fandom_parser.parse_fandom_page(html, source_url=page_url)


def to_extraction_results(
    rows: list[dict], post: dict, *, include_expired: bool = False
) -> list[dict]:
    """Public shim — see ``collectors.fandom_parser.to_extraction_results``."""
    return fandom_parser.to_extraction_results(
        rows, post, include_expired=include_expired
    )


def _parse_api_response(payload: dict, fallback_url: str) -> str:
    """Extract ``parse.text['*']`` HTML from a MediaWiki ``action=parse`` response.

    Returns the rendered HTML string. Raises ``ValueError`` (a
    non-network, non-retryable error) when the payload is missing
    the required structure so the caller can fall through to the
    desktop-URL fallback path. The check is intentionally explicit:
    a ``KeyError`` or ``TypeError`` from a malformed API response
    must NOT be retried — the upstream is just returning junk and
    waiting will not fix it.
    """
    if not isinstance(payload, dict):
        raise ValueError(
            f"Fandom API response is not a JSON object: type={type(payload).__name__}"
        )
    parse_obj = payload.get("parse")
    if not isinstance(parse_obj, dict):
        raise ValueError("Fandom API response missing 'parse' object")
    text_obj = parse_obj.get("text")
    if not isinstance(text_obj, dict):
        raise ValueError("Fandom API response missing 'parse.text' object")
    html = text_obj.get("*")
    if not isinstance(html, str) or not html:
        raise ValueError("Fandom API response missing 'parse.text.*' HTML string")
    return html


class FandomCollector:
    """Collect the Fandom GL Promotional Code page."""

    def __init__(self):
        # NOTE: we deliberately do NOT cache a long-lived
        # ``requests.Session`` here. The 6-hour cycle makes pooled
        # keep-alive sockets very likely to be silently closed by
        # an upstream gateway or NAT between cycles, which would surface
        # as ``RemoteDisconnected`` on the next fetch. The P1b fix
        # is to open a fresh session per fetch (see ``_open_session``).
        self._ua_index = 0
        self._timeout = config.FANDOM_GL_REQUEST_TIMEOUT_SECONDS
        self._page_url = config.FANDOM_GL_PAGE_URL
        self._api_url = config.FANDOM_GL_API_URL

    def _next_user_agent(self) -> str:
        ua = USER_AGENTS[self._ua_index]
        self._ua_index = (self._ua_index + 1) % len(USER_AGENTS)
        return ua

    # ── Transport ───────────────────────────────────────────────────────────

    def _fetch_api_html(self) -> str:
        """Fetch the page HTML from the MediaWiki ``action=parse`` API.

        Returns the rendered page HTML (``parse.text['*']``). Raises
        ``requests.HTTPError`` on non-2xx, ``ValueError`` on a
        malformed JSON response (NOT retried), and
        ``TRANSIENT_EXCEPTIONS`` for transient network errors (which
        ``fetch_with_retry`` will retry).

        Per the task spec, *all* non-2xx HTTP responses are treated as
        permanent failures — even 5xx / 429. We deliberately do NOT
        raise via ``Response.raise_for_status()`` because that would
        attach ``exc.response`` and let ``fetch_with_retry`` see a
        retryable status. By raising a plain ``HTTPError`` without a
        ``response=`` kwarg we force the retry helper into its
        permanent branch and surface a hard fail immediately, which
        is what the operator wants to see in the Telegram alert.
        """
        session = _open_session(self._next_user_agent())
        try:
            resp = session.get(self._api_url, timeout=self._timeout)
        finally:
            session.close()
        if resp.status_code != 200:
            raise requests.HTTPError(
                f"Fandom GL API returned status {resp.status_code} "
                f"for url={self._api_url}"
            )
        # json() raises ``requests.exceptions.JSONDecodeError``
        # (subclass of ``ValueError``) on malformed payloads — we
        # want to treat that as a non-retryable hard fail, not as a
        # transient network blip.
        payload = resp.json()
        return _parse_api_response(payload, self._page_url)

    def _fetch_desktop_html(self) -> str:
        """Fallback: fetch the desktop page HTML.

        Best-effort: the desktop URL is rate-limited / Cloudflare-
        challenged, so a 403 here is expected and bubbles up as a
        hard fail (the caller marks the source unavailable). This
        exists only so the cycle does not silently lose a day's
        Fandom data when the MediaWiki API itself hiccups.
        """
        session = _open_session(self._next_user_agent())
        try:
            resp = session.get(self._page_url, timeout=self._timeout)
        finally:
            session.close()
        if resp.status_code != 200:
            raise requests.HTTPError(
                f"Fandom GL desktop page returned status {resp.status_code} "
                f"for url={self._page_url}"
            )
        return resp.text

    def _fetch_html(self) -> str:
        """Top-level fetch: prefer the API, fall back to desktop on error.

        The API call is wrapped in ``fetch_with_retry`` so transient
        network exceptions (``ConnectionError`` / ``ReadTimeout`` /
        ``RemoteDisconnected``) get the (3s, 6s, 9s) backoff. Per the
        task spec, non-2xx HTTP responses are NOT retried — they
        trigger a single attempt at the desktop URL (also no retry),
        and if that also fails, the failure propagates so the caller
        can mark the source unavailable.
        """
        def api_call() -> str:
            return self._fetch_api_html()

        try:
            return fetch_with_retry(api_call, label="fandom_gl_api")
        except (requests.HTTPError, ValueError) as primary_err:
            # Non-retryable primary failure → single desktop attempt.
            # We log the primary error so the operator can see why
            # the fallback fired.
            logger.warning(
                "Fandom GL API primary fetch failed (%s: %s); "
                "falling back to desktop URL %s",
                type(primary_err).__name__, primary_err, self._page_url,
            )
            return self._fetch_desktop_html()

    # ── Public contract ─────────────────────────────────────────────────────

    def fetch_recent_posts(
        self, checkpoint: Optional[dict] = None
    ) -> tuple[list[dict], Optional[dict]]:
        """Fetch the Fandom GL Promotional Code page.

        t_2885a60d — the emit-gating key is now the **canonical
        active-row-payload sha**, NOT the raw-API/desktop-HTML parent
        sha. Non-code-area noise (Fandom ads, side nav, footer,
        recent-edits panels) updates the raw parent sha but does NOT
        change the publishable code row set, so it no longer re-emits
        the synthetic post and forces a useless LLM cycle.

        Fandom-specific: rows whose ``status`` is ``"expired"`` are
        excluded from the canonical hash so an expiry-date pass that
        flips an active row to expired (or adds new expired rows) does
        NOT re-emit — expired rows never reach the publish queue
        anyway.

        Args:
            checkpoint: Optional checkpoint dict. May carry either or
                both of:
                  * ``last_seen_code_payload_sha256`` — the new emit
                    gate (canonical active-row-set hash).
                  * ``last_seen_text_sha256`` — the raw-API/desktop
                    parent sha (kept as a raw-observability /
                    migration alias; no longer gates emission).
                On a checkpoint match the method returns
                ``([], None)`` so the cycle skips the LLM step.

        Returns:
            ``(posts, checkpoint_update)`` tuple. ``posts`` is a
            single-element list when the canonical active-row payload
            changed; ``[]`` when nothing changed.

            ``checkpoint_update`` carries BOTH
            ``last_seen_code_payload_sha256`` (the new emit gate) AND
            ``last_seen_text_sha256`` (the raw parent sha — kept for
            observability and migration) plus ``last_seen_url`` /
            ``last_seen_text_snippet`` / etc.

            The synthetic post always carries
            ``_fandom_active_rows`` / ``_fandom_expired_rows`` so
            downstream pipeline stages can refuse to publish expired
            codes.
        """
        html = self._fetch_html()
        parent_sha = _text_sha256(html)

        # Run the deterministic parser FIRST so the emit gate reflects
        # the canonical row set (not the raw API / desktop HTML).
        # The empty-active-row canonical hash is distinct from any
        # non-empty one, so a page that loses its active table IS
        # detected as a payload change and re-emitted.
        rows = fandom_parser.parse_fandom_page(
            html, source_url=self._page_url
        )
        active_rows = sum(1 for r in rows if r.get("status") != "expired")
        expired_rows = sum(1 for r in rows if r.get("status") == "expired")
        code_payload_sha = _canonical_code_payload_sha256(rows)

        # Migration path (Phase 2 / t_d9bb57bd):
        #
        # A checkpoint written before t_2885a60d carries ONLY
        # ``last_seen_text_sha256``. We can't compare the current
        # canonical active-row payload sha against a baseline we
        # don't have, so the only safe options are:
        #
        #   * suppress if the raw parent sha matches (the easy
        #     case — a quiet page that didn't change at all);
        #   * suppress on a raw mismatch AND absorb the current
        #     canonical sha into the checkpoint so the NEXT cycle
        #     has a real baseline to compare against.
        #
        # Emitting on a raw mismatch was the legacy behaviour, but
        # it lets a non-code-area noise change (Fandom ads, side
        # nav, footer chrome, recent-edits panels) cause the
        # collector to ship a synthetic post whose publishable
        # active-row set may be entirely unchanged from the
        # historical baseline — which is exactly the public-publish
        # wash the audit (t_d9bb57bd) flags.
        #
        # Trade-off (explicit, per task body 方案 1): on the
        # migration cycle, any between-deploy codes are absorbed
        # into the baseline and will only surface on the cycle
        # AFTER the migration. Avoiding the wash wins.
        if checkpoint:
            prior_code_sha = checkpoint.get(_CODE_PAYLOAD_SHA_KEY)
            prior_raw_sha = checkpoint.get(_RAW_PARENT_SHA_KEY)
            if prior_code_sha:
                # Phase 2 path: canonical active-row sha is the
                # emit gate.
                if prior_code_sha == code_payload_sha:
                    logger.info(
                        "Fandom GL code payload unchanged; sha=%s",
                        code_payload_sha[:12],
                    )
                    return [], None
            elif prior_raw_sha is not None:
                # Legacy raw-only migration path. Two sub-cases:
                if prior_raw_sha == parent_sha:
                    # Raw parent unchanged → safe suppress.
                    logger.info(
                        "Fandom GL legacy raw-parent sha matches; "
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
                    "Fandom GL legacy raw-only checkpoint with raw mismatch; "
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

        post = _build_synthetic_post(
            parent_html=html,
            text=html,
            page_url=self._page_url,
            active_rows=active_rows,
            expired_rows=expired_rows,
        )

        checkpoint_update = {
            # New emit gate (Phase 2 / t_2885a60d).
            "last_seen_code_payload_sha256": code_payload_sha,
            # Raw parent sha — kept as observability / migration alias.
            "last_seen_text_sha256": parent_sha,
            "last_seen_url": self._page_url,
            "last_seen_text_snippet": html[: config.CHECKPOINT_SNIPPET_MAX_CHARS],
        }
        logger.info(
            "Fandom GL page changed: raw_parent_sha=%s code_payload_sha=%s active=%d expired=%d",
            parent_sha[:12], code_payload_sha[:12], active_rows, expired_rows,
        )
        return [post], checkpoint_update


__all__ = [
    "FandomCollector",
    "FANDOM_GL_PAGE_URL",
    "FANDOM_GL_API_URL",
    "FANDOM_GL_ACCOUNT",
    "parse_page",
    "to_extraction_results",
]
