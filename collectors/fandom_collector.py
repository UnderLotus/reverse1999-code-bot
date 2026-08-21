"""Fandom GL Promotional Code page collector.

The MediaWiki API remains the primary transport with desktop HTML fallback.
Changed raw HTML is emitted in full; code and expiry decisions belong only to
``LLMFineFilter``.
"""

import hashlib
import logging
from datetime import datetime, timezone
from typing import Optional

import requests

import config
from collectors.jina_reader import (
    JinaReaderError,
    fetch_jina_markdown,
    html_to_readable_text,
)
from collectors.retry import fetch_with_retry
from storage.checkpoints import (
    build_transport_checkpoint_update,
    is_transport_checkpoint_v2,
    transport_checkpoint_slot,
)

logger = logging.getLogger(__name__)


# Raw HTML checkpoint key.
_RAW_PARENT_SHA_KEY = "last_seen_text_sha256"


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
    raw_source_kind: str,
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
        "raw_source_kind": raw_source_kind,
    }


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

    def _fetch_source(self) -> tuple[str, str]:
        try:
            return (
                fetch_jina_markdown(
                    self._page_url,
                    timeout=self._timeout,
                    label="fandom_gl_jina",
                ),
                "fandom_gl_jina_markdown",
            )
        except (requests.RequestException, JinaReaderError) as exc:
            logger.warning(
                "Fandom Jina fetch failed (%s: %s); falling back to direct transport",
                type(exc).__name__,
                exc,
            )
            return html_to_readable_text(self._fetch_html()), "fandom_gl_direct_text"

    # ── Public contract ─────────────────────────────────────────────────────

    def fetch_recent_posts(
        self, checkpoint: Optional[dict] = None
    ) -> tuple[list[dict], Optional[dict]]:
        """Emit the full page whenever its raw HTML changes.

        Collection performs transport validation and raw change detection only.
        Code identification and active/expired decisions belong exclusively to
        ``LLMFineFilter``.
        """
        if isinstance(checkpoint, dict) and checkpoint.get("_transport_checkpoint_corrupted"):
            raise ValueError(
                "Fandom checkpoint corrupted: "
                + str(checkpoint.get("_transport_checkpoint_reason"))
            )
        content, source_kind = self._fetch_source()
        transport = "jina" if "jina" in source_kind else "direct"
        parent_sha = _text_sha256(content)
        slot = {
            "last_seen_text_sha256": parent_sha,
            "raw_source_kind": source_kind,
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "last_seen_url": self._page_url,
            "last_seen_text_snippet": content[: config.CHECKPOINT_SNIPPET_MAX_CHARS],
        }
        prior_slot = transport_checkpoint_slot(checkpoint, transport)
        prior_sha = (prior_slot or {}).get(_RAW_PARENT_SHA_KEY)
        update = build_transport_checkpoint_update(checkpoint, transport, slot)
        if prior_sha == parent_sha:
            if not is_transport_checkpoint_v2(checkpoint):
                logger.info(
                    "Fandom GL transport=%s slot=migration-equal sha=%s",
                    transport, parent_sha[:12],
                )
                return [], update
            logger.info(
                "Fandom GL transport=%s slot=hit unchanged sha=%s",
                transport, parent_sha[:12],
            )
            return [], None

        post = _build_synthetic_post(
            parent_html=content,
            text=content,
            page_url=self._page_url,
            raw_source_kind=source_kind,
        )
        logger.info(
            "Fandom GL transport=%s slot=%s sha=%s",
            transport, "miss" if prior_slot is None else "changed", parent_sha[:12],
        )
        return [post], update

__all__ = [
    "FandomCollector",
    "FANDOM_GL_PAGE_URL",
    "FANDOM_GL_API_URL",
    "FANDOM_GL_ACCOUNT",
]
