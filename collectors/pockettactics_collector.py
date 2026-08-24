"""Pocket Tactics GL codes-page collector.

The collector handles transport, raw change detection, and generic upstream
freshness metadata. It emits changed HTML in full and performs no deterministic
redemption-code extraction.
"""

from __future__ import annotations

import hashlib
import logging
import re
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
from storage.checkpoints import (
    build_transport_checkpoint_update,
    is_transport_checkpoint_v2,
    latest_transport_value,
    transport_checkpoint_slot,
)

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


def _checkpoint_freshness(checkpoint: dict | None) -> str | None:
    v = latest_transport_value(checkpoint, "last_seen_article_modified_time")
    return str(v) if v else None


def _checkpoint_sha(checkpoint: dict | None, transport: str = "direct") -> str | None:
    slot = transport_checkpoint_slot(checkpoint, transport)
    v = slot.get("last_seen_text_sha256") if slot else None
    return str(v) if v else None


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


def _extract_article_modified_time(html: str) -> str | None:
    """Read generic page freshness metadata without identifying codes."""
    for tag in re.findall(r"<meta\b[^>]*>", html, flags=re.IGNORECASE):
        attrs = {
            key.lower(): value
            for key, value in re.findall(
                r"([:\w-]+)\s*=\s*[\"']([^\"']*)[\"']", tag
            )
        }
        if attrs.get("property", "").lower() == "article:modified_time":
            return attrs.get("content") or None
    return None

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

    def _fetch_source(self) -> tuple[str, str, str | None]:
        try:
            content = fetch_jina_markdown(
                POCKETTACTICS_URL,
                timeout=self._timeout,
                label="pockettactics_jina",
            )
            return content, "pockettactics_jina_markdown", None
        except (requests.RequestException, JinaReaderError) as exc:
            logger.warning(
                "Pocket Tactics Jina fetch failed (%s: %s); "
                "falling back to direct HTML",
                type(exc).__name__,
                exc,
            )
            html = self._fetch_page()
            return (
                html_to_readable_text(html),
                "pockettactics_direct_text",
                _extract_article_modified_time(html),
            )

    def fetch_recent_posts(
        self, checkpoint: dict | None = None
    ) -> tuple[list[dict], dict | None]:
        """Emit the full page whenever its raw HTML changes.

        The collector keeps transport and freshness checks, but performs no
        deterministic code extraction. All code decisions belong to the LLM.
        """
        if not config.ENABLE_POCKETTACTICS:
            logger.info("Pocket Tactics disabled by env (ENABLE_POCKETTACTICS=false)")
            return [], None

        if isinstance(checkpoint, dict) and checkpoint.get("_transport_checkpoint_corrupted"):
            raise ValueError(
                "Pocket Tactics checkpoint corrupted: "
                + str(checkpoint.get("_transport_checkpoint_reason"))
            )
        content, source_kind, new_freshness = self._fetch_source()
        transport = "jina" if "jina" in source_kind else "direct"
        raw_sha = _text_sha256(content)
        # Semantic change detection (see wikiru_collector): hash the
        # envelope-free body so volatile Jina metadata cannot flip the slot
        # every cycle while article_modified_time stays frozen.
        body_sha = _text_sha256(extract_markdown_body(content))
        prior_slot = transport_checkpoint_slot(checkpoint, transport)
        prior_sha = (prior_slot or {}).get("last_seen_text_sha256")
        compact_text = re.sub(r"\s+", " ", content).strip()
        snippet = compact_text[: config.CHECKPOINT_SNIPPET_MAX_CHARS]
        old_freshness = _checkpoint_freshness(checkpoint)
        if transport == "direct" and _is_strictly_older(new_freshness, old_freshness):
            logger.warning(
                "Pocket Tactics transport=direct freshness regressed old=%r new=%r; "
                "slot preserved",
                old_freshness, new_freshness,
            )
            return [], None

        effective_freshness = new_freshness or old_freshness
        slot = {
            "last_seen_text_sha256": body_sha,
            "last_seen_raw_sha256": raw_sha,
            "last_seen_article_modified_time": effective_freshness,
            "raw_source_kind": source_kind,
            "observed_at": datetime.now(UTC).isoformat(),
            "last_seen_url": POCKETTACTICS_URL,
            "last_seen_text_snippet": snippet,
        }
        checkpoint_update = build_transport_checkpoint_update(
            checkpoint, transport, slot
        )
        if prior_sha == body_sha:
            if not is_transport_checkpoint_v2(checkpoint):
                logger.info(
                    "Pocket Tactics transport=%s slot=migration-equal sha=%s",
                    transport, body_sha[:12],
                )
                return [], checkpoint_update
            logger.info(
                "Pocket Tactics transport=%s slot=hit unchanged sha=%s",
                transport, body_sha[:12],
            )
            return [], None
        if (
            (prior_slot or {}).get("last_seen_raw_sha256") is None
            and prior_sha == raw_sha
        ):
            # One-time migration: pre-semantic slots (and legacy flat
            # checkpoints) store the FULL raw-response sha. When the raw
            # snapshot is byte-identical the page cannot have changed —
            # adopt the semantic gate silently via a checkpoint-only
            # update (no post, no LLM work).
            logger.info(
                "Pocket Tactics transport=%s legacy raw-sha checkpoint "
                "migrated to semantic sha=%s; page unchanged",
                transport, body_sha[:12],
            )
            return [], checkpoint_update

        post = {
            "id": f"pt_{body_sha[:16]}",
            "text": content,
            "created_at": effective_freshness or "",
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
            "_pockettactics_article_modified_time": effective_freshness,
            "raw_payload_sha256": raw_sha,
            "raw_payload_excerpt": compact_text[: config.RAW_PAYLOAD_EXCERPT_MAX_CHARS],
            "raw_source_kind": source_kind,
        }
        logger.info(
            "Pocket Tactics transport=%s slot=%s freshness=%s sha=%s",
            transport, "miss" if prior_slot is None else "changed",
            effective_freshness, body_sha[:12],
        )
        return [post], checkpoint_update

__all__ = [
    "PocketTacticsCollector",
    "POCKETTACTICS_URL",
]
