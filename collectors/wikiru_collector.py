"""Wikiru JP page collector.

The collector fetches the full source page, emits it when the semantic page
body changes (envelope-free hash; see ``jina_reader.extract_markdown_body``),
and leaves every redemption-code decision to ``LLMFineFilter``.
"""

import hashlib
import logging
from datetime import UTC, datetime

import requests

import config
from collectors.jina_reader import (
    JinaReaderError,
    extract_markdown_body,
    fetch_jina_markdown,
    html_to_readable_text,
)
from collectors.retry import fetch_with_retry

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
    raw_source_kind: str,
) -> dict:
    """Build the synthetic post dict that downstream pipeline stages consume."""
    parent_sha = _text_sha256(parent_html)
    text_sha = _text_sha256(text)
    return {
        "id": f"wikiru_jp_{text_sha[:12]}",
        "text": text,
        "content_sha256": text_sha,
        "created_at": datetime.now(UTC).isoformat(),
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
        "raw_source_kind": raw_source_kind,
    }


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

    def _fetch_source(self) -> tuple[str, str]:
        try:
            return (
                fetch_jina_markdown(
                    self._page_url,
                    timeout=self._timeout,
                    label="wikiru_jp_jina",
                ),
                "wikiru_jp_jina_markdown",
            )
        except (requests.RequestException, JinaReaderError) as exc:
            logger.warning(
                "Wikiru Jina fetch failed (%s: %s); falling back to direct HTML",
                type(exc).__name__,
                exc,
            )
            return html_to_readable_text(self._fetch_html()), "wikiru_jp_direct_text"

    def fetch_recent_posts(
        self, checkpoint: dict | None = None
    ) -> tuple[list[dict], dict | None]:
        """Emit the full page whenever its semantic body changes.

        Collection performs transport validation and envelope-free change
        detection only; volatile Jina metadata alone never triggers an emit.
        Code identification belongs exclusively to ``LLMFineFilter``.
        """
        content, source_kind = self._fetch_source()
        raw_sha = _text_sha256(content)
        # Semantic change detection: hash the envelope-free body so volatile
        # Jina metadata (Title / URL Source churn, blank-line jitter) can no
        # longer masquerade as a page change every cycle. The raw sha is kept
        # for audit (checkpoint alias + raw_payload observability).
        semantic_sha = _text_sha256(extract_markdown_body(content))
        prior_semantic = (checkpoint or {}).get("last_seen_code_payload_sha256")
        prior_legacy = (checkpoint or {}).get(_RAW_PARENT_SHA_KEY)
        if semantic_sha == prior_semantic or (
            prior_semantic is None and prior_legacy == semantic_sha
        ):
            logger.info(
                "Wikiru JP page unchanged; semantic_sha=%s", semantic_sha[:12]
            )
            return [], None
        if prior_semantic is None and prior_legacy == raw_sha:
            # One-time migration: a pre-semantic checkpoint stores the FULL
            # raw-response sha. When the raw snapshot is byte-identical, the
            # page cannot have changed — adopt the semantic gate silently by
            # persisting a checkpoint-only update (no post, no LLM work).
            logger.info(
                "Wikiru JP legacy raw-sha checkpoint migrated to "
                "semantic_sha=%s; page unchanged", semantic_sha[:12]
            )
            return [], {
                "last_seen_code_payload_sha256": semantic_sha,
                "last_seen_text_sha256": raw_sha,
                "last_seen_url": self._page_url,
                "last_seen_text_snippet": extract_markdown_body(content)[
                    : config.CHECKPOINT_SNIPPET_MAX_CHARS
                ],
            }

        post = _build_synthetic_post(
            parent_html=content,
            text=content,
            page_url=self._page_url,
            raw_source_kind=source_kind,
        )
        checkpoint_update = {
            # Canonical emit gate (matches Bahamut's content-hash checkpoint:
            # _save_content_hash_checkpoint promotes this key to cursor_value).
            "last_seen_code_payload_sha256": semantic_sha,
            # Raw response sha retained as the audit alias.
            "last_seen_text_sha256": raw_sha,
            "last_seen_url": self._page_url,
            "last_seen_text_snippet": extract_markdown_body(content)[
                : config.CHECKPOINT_SNIPPET_MAX_CHARS
            ],
        }
        logger.info(
            "Wikiru JP page changed: raw_sha=%s semantic_sha=%s",
            raw_sha[:12], semantic_sha[:12],
        )
        return [post], checkpoint_update

__all__ = [
    "WikiruCollector",
    "WIKIRU_PAGE_URL",
    "WIKIRU_ACCOUNT",
]
