"""
R1999 Code Bot v2 — Bluesky publishing bot (AT Protocol / app.bsky.feed.post).

Implements both dry-run and live modes per task t_edb7cdb2 spec.
Dry-run is the default; live mode is activated by setting PUBLISH_DRY_RUN=false
and providing BLUESKY_HANDLE + BLUESKY_APP_PASSWORD.

Session reuse: the client is lazily initialized once and reused across posts
to avoid hitting createSession rate limits (30/5min, 300/day).
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime

from atproto import Client
from atproto.exceptions import AtProtocolError

import config

# t_2909a5a6: shared rich-text builder. Every live send path in this
# module routes through ``build_post_payload`` so the regex / offset /
# facet-construction logic lives in exactly one place. See
# ``publisher.rich_text`` for the construction contract.
from publisher.rich_text import build_post_payload
from storage import db

logger = logging.getLogger(__name__)

RESPONSE_EXCERPT_MAX_CHARS = 500


def _parse_db_timestamp(raw: object) -> float | None:
    """Parse a SQLite timestamp (CURRENT_TIMESTAMP UTC or ISO string) to epoch."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1]
    try:
        return datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


class ConfigurationError(Exception):
    """Raised when a required configuration credential is missing."""


class BlueskyPublisher:
    """Publish formatted redeem code posts via the Bluesky Firehose (AT Protocol)."""

    def __init__(self):
        self._last_post_time: float = 0.0
        self._client: Client | None = None
        self._session_initialized: bool = False
        if config.PUBLISH_DRY_RUN:
            logger.info("BlueskyPublisher: dry-run mode (PUBLISH_DRY_RUN=true)")
        else:
            logger.info("BlueskyPublisher: live mode (PUBLISH_DRY_RUN=false)")

    # ── Session management (lazy init, reused) ─────────────────────────────────

    def _ensure_session(self) -> Client:
        """
        Lazily create and cache the AT Protocol client session.

        Session is created once and reused for all posts in this cycle.
        The atproto Client handles token refresh automatically on 401.
        """
        if self._client is None:
            self._client = Client(base_url=config.BLUESKY_SERVICE_URL)
        return self._client

    def _login(self, client: Client) -> None:
        """Authenticate with the Bluesky App Password."""
        client.login(login=config.BLUESKY_HANDLE, password=config.BLUESKY_APP_PASSWORD)
        self._session_initialized = True
        logger.info("BlueskyPublisher: session created for handle=%s", config.BLUESKY_HANDLE)

    # ── Shared live send construction (t_2909a5a6) ─────────────────────────────
    #
    # Every live send path in this module — single, batch, code-health,
    # status-health — calls :func:`_send_with_facets` so the rich-text
    # construction (UTF-8 byte offsets, CJK-aware hashtag matching,
    # typed ``app.bsky.richtext.facet#tag`` features) lives in exactly
    # one place. The helper is the single source of truth for how
    # formatter text becomes an AT Protocol payload.
    #
    # Contract:
    #   * ``post_text`` is the formatter's output (already byte-final
    #     under the 300-grapheme budget). The helper MUST NOT mutate
    #     the text — only construct facets around it.
    #   * ``langs`` defaults to ``["en"]`` to match the pre-existing
    #     behaviour of every path that called ``client.send_post``
    #     directly with ``langs=["en"]``.
    #   * The returned object is whatever ``Client.send_post`` returns
    #     (typed ``CreateRecordResponse`` in atproto >= 0.3); the four
    #     caller paths keep their existing URI extraction semantics.
    #
    # Failure semantics:
    #   * ``AtProtocolError`` propagates to the caller so each path
    #     can apply its own retry / rate-limit / credential error
    #     handling (e.g. 429 stops the cycle for single / batch but
    #     is logged-and-returned-False for the health-check paths).
    #   * Other exceptions also propagate — same rationale.

    def _send_with_facets(
        self,
        client: Client,
        post_text: str,
        langs: list[str] | None = None,
    ):
        """
        Build the rich-text payload and call ``client.send_post``.

        Returns the atproto SDK's ``CreateRecordResponse`` so the
        caller can extract ``.uri`` / ``.cid`` exactly as it did
        before this slice landed.
        """
        if langs is None:
            langs = ["en"]
        text_out, facets = build_post_payload(post_text, langs=langs)
        return client.send_post(text_out, langs=langs, facets=facets or None)

    # ── Credential validation ──────────────────────────────────────────────────

    def _validate_credentials(self) -> None:
        """
        Verify Bluesky handle and app password are present.

        Raises ConfigurationError with a list of missing field names.
        """
        missing: list[str] = []
        if not config.BLUESKY_HANDLE:
            missing.append("BLUESKY_HANDLE")
        if not config.BLUESKY_APP_PASSWORD:
            missing.append("BLUESKY_APP_PASSWORD")
        if missing:
            raise ConfigurationError(
                f"BlueskyPublisher: missing required credentials: {', '.join(missing)}"
            )

    # ── Rate-limit helpers ─────────────────────────────────────────────────────

    def _can_publish(self) -> bool:
        """
        Check whether we're allowed to publish now based on rate limits.

        Source of truth is the durable ``publish_attempts`` table, NOT
        process memory:

          * min-interval compares against the latest live success row
            (``status='success'`` with a ``provider_post_id``), so a
            container restart can no longer skip the check for the first
            post. ``self._last_post_time`` is only a fallback cache used
            when the DB has no success rows yet.
          * the hourly limit counts DISTINCT ``provider_post_id`` values,
            so a composite batch covering N codes counts as ONE post
            (the previous extracted_codes-based counter counted N).

        In dry-run mode this always returns True so that logging is not
        blocked; actual publishing is controlled by publish_new_codes /
        publish_batch returning 0.
        """
        if config.PUBLISH_DRY_RUN:
            return True

        last_ts = _parse_db_timestamp(db.latest_live_success_time())
        if last_ts is None and self._last_post_time:
            last_ts = self._last_post_time

        if last_ts:
            elapsed = time.time() - last_ts
            if elapsed < config.PUBLISH_MIN_INTERVAL_SECONDS:
                logger.debug(
                    "Min interval not met: %.0f s remaining",
                    config.PUBLISH_MIN_INTERVAL_SECONDS - elapsed,
                )
                return False

        recent_count = db.count_recent_live_posts(since_minutes=60)
        if recent_count >= config.PUBLISH_MAX_PER_HOUR:
            logger.info(
                "Hourly limit reached: %d live post(s) in last hour", recent_count
            )
            return False

        return True

    # ── Core publishing ────────────────────────────────────────────────────────

    def publish_new_codes(self, formatted_codes: list[tuple[int, str]]) -> int:
        """
        Publish codes that haven't been published yet, respecting rate limits.

        Args:
            formatted_codes: List of (code_id, post_text) tuples.

        Returns:
            Number of successfully published posts.
        """
        if not formatted_codes:
            return 0

        if config.PUBLISH_DRY_RUN:
            return self._publish_dry_run(formatted_codes)
        else:
            return self._publish_live(formatted_codes)

    # ── Composite / batch publishing (t_8d2585d2 / Blocker 1) ─────────────────

    def publish_batch(
        self,
        batched_payloads: list[tuple[list[int], str]],
    ) -> int:
        """
        Publish a list of composite/batched posts.

        Each payload is a (code_ids, post_text) tuple where `code_ids` is
        the list of underlying extracted_codes.id values that share the
        same post text (so a single success mark_published call covers
        the whole batch). The text is published once.

        Args:
            batched_payloads: list of (code_ids, post_text) tuples.

        Returns:
            Number of successfully published BATCHES (= number of
            mark_published fan-outs, not the number of underlying codes).

        Dry-run vs live:
            Mirrors publish_new_codes: dry-run logs the batch text once
            per batch (not per code) and records a single publish_attempt
            row with status='dry_run' per code_id in the batch. The
            mark_published call is intentionally skipped in dry-run.

        Failure semantics:
            Same as publish_new_codes: 429 stops the cycle, other errors
            skip the current batch and continue. Credentials missing in
            live mode → ConfigurationError.
        """
        if not batched_payloads:
            return 0

        if config.PUBLISH_DRY_RUN:
            return self._publish_batch_dry_run(batched_payloads)
        else:
            return self._publish_batch_live(batched_payloads)

    def _publish_batch_dry_run(
        self,
        batched_payloads: list[tuple[list[int], str]],
    ) -> int:
        """Dry-run: log each batch once, record a publish_attempt per code."""
        logger.info(
            "BlueskyPublisher dry-run: %d composite batch(es) queued (skipping publish)",
            len(batched_payloads),
        )
        published_count = 0
        for code_ids, post_text in batched_payloads:
            logger.info(
                "[dry-run] queued composite batch | codes=%s | text=%s",
                code_ids,
                post_text[:80],
            )
            for code_id in code_ids:
                db.record_publish_attempt(
                    code_id=code_id,
                    dry_run=True,
                    request_text=post_text,
                    status="dry_run",
                    http_status=None,
                    provider_post_id=None,
                    response_excerpt=None,
                )
            published_count += 1
        return published_count

    def _publish_batch_live(
        self,
        batched_payloads: list[tuple[list[int], str]],
    ) -> int:
        """Live: post each batch once; mark all underlying codes published."""
        self._validate_credentials()
        client = self._ensure_session()
        if not self._session_initialized:
            self._login(client)

        published_batches = 0
        for code_ids, post_text in batched_payloads:
            if not self._can_publish():
                logger.info(
                    "BlueskyPublisher: rate-limit check blocked, skipping remaining batches"
                )
                break

            try:
                resp = self._send_with_facets(client, post_text)
                uri: str | None = None
                if isinstance(resp, dict):
                    uri = resp.get("uri")
                elif hasattr(resp, "uri") and resp.uri:
                    uri = resp.uri

                if not uri:
                    logger.warning(
                        "BlueskyPublisher batch: send_post returned unexpected type %s; "
                        "code_ids=%s NOT marked published",
                        type(resp).__name__,
                        code_ids,
                    )
                    for code_id in code_ids:
                        db.record_publish_attempt(
                            code_id=code_id,
                            dry_run=False,
                            request_text=post_text,
                            status="atproto_error",
                            http_status=None,
                            provider_post_id=None,
                            response_excerpt=f"unexpected response type: {type(resp).__name__}",
                        )
                    continue

                logger.info(
                    "BlueskyPublisher batch: posted | codes=%s | uri=%s",
                    code_ids,
                    uri,
                )
                for code_id in code_ids:
                    db.record_publish_attempt(
                        code_id=code_id,
                        dry_run=False,
                        request_text=post_text,
                        status="success",
                        http_status=200,
                        provider_post_id=uri,
                        response_excerpt=None,
                    )
                    db.mark_published(code_id)
                published_batches += 1
                self._last_post_time = time.time()

            except AtProtocolError as exc:
                status_code = getattr(exc, "status_code", None) or (
                    429 if "429" in str(exc) else 0
                )
                is_rate_limit = status_code == 429 or "429" in str(exc)
                excerpt = str(exc)[:RESPONSE_EXCERPT_MAX_CHARS]
                logger.warning(
                    "BlueskyPublisher batch: %s for codes=%s: %s",
                    "rate_limit" if is_rate_limit else "atproto_error",
                    code_ids,
                    excerpt,
                )
                for code_id in code_ids:
                    db.record_publish_attempt(
                        code_id=code_id,
                        dry_run=False,
                        request_text=post_text,
                        status="rate_limited" if is_rate_limit else "atproto_error",
                        http_status=status_code if status_code else None,
                        provider_post_id=None,
                        response_excerpt=excerpt,
                    )
                if is_rate_limit:
                    break

            except Exception as exc:
                excerpt = str(exc)[:RESPONSE_EXCERPT_MAX_CHARS]
                logger.error(
                    "BlueskyPublisher batch: network/client error for codes=%s: %s",
                    code_ids,
                    excerpt,
                )
                for code_id in code_ids:
                    db.record_publish_attempt(
                        code_id=code_id,
                        dry_run=False,
                        request_text=post_text,
                        status="network_error",
                        http_status=None,
                        provider_post_id=None,
                        response_excerpt=excerpt,
                    )
                # Continue to next batch

        return published_batches

    # ── Dry-run path ───────────────────────────────────────────────────────────

    def _publish_dry_run(self, formatted_codes: list[tuple[int, str]]) -> int:
        """
        Dry-run: log queued post text/code_id, record each attempt, return 0.
        Does not call any network endpoint and does not mark codes published.
        """
        logger.info(
            "BlueskyPublisher dry-run: skipping publish (%d codes queued)",
            len(formatted_codes),
        )
        for code_id, post_text in formatted_codes:
            logger.info(
                "[dry-run] queued post | code_id=%d | text=%s",
                code_id,
                post_text[:80],
            )
            db.record_publish_attempt(
                code_id=code_id,
                dry_run=True,
                request_text=post_text,
                status="dry_run",
                http_status=None,
                provider_post_id=None,
                response_excerpt=None,
            )
        return 0

    # ── Live path ─────────────────────────────────────────────────────────────

    def _publish_live(self, formatted_codes: list[tuple[int, str]]) -> int:
        """
        Live mode: validate credentials, post each message via AT Protocol.

         - Success  (2xx)       → record provider_post_id (URI), mark_published
        -  Non-2xx failure      → record status/body excerpt, do NOT mark
        -  429 Rate Limit       → log reset time, stop this cycle immediately
        -  AtProtocolError      → log excerpt, do NOT mark, continue to next code
        -  Network/client error → do NOT mark, continue to next code
        -  Missing credential   → raise ConfigurationError (queue untouched)
        """
        self._validate_credentials()
        client = self._ensure_session()

        # Initialize session once if not yet authenticated
        if not self._session_initialized:
            self._login(client)

        published_count = 0
        for code_id, post_text in formatted_codes:
            if not self._can_publish():
                logger.info(
                    "BlueskyPublisher: rate-limit check blocked, skipping remaining codes"
                )
                break

            try:
                resp = self._send_with_facets(client, post_text)
                # Success — extract URI and CID from response.
                # atproto >= 0.3 returns atproto_types.CreateRecordResponse (object with
                # .uri / .cid attributes). Older versions returned dict with 'uri' key.
                # Support both; if URI cannot be obtained the record is not complete.
                uri: str | None = None
                if isinstance(resp, dict):
                    uri = resp.get("uri")
                elif hasattr(resp, "uri") and resp.uri:
                    uri = resp.uri

                if not uri:
                    # atproto returned an unexpected type — treat as failed publish
                    # so we do NOT mark the code as published.
                    logger.warning(
                        "BlueskyPublisher: send_post returned unexpected type %s "
                        "(uri/cid unavailable); code_id=%d NOT marked published",
                        type(resp).__name__,
                        code_id,
                    )
                    db.record_publish_attempt(
                        code_id=code_id,
                        dry_run=False,
                        request_text=post_text,
                        status="atproto_error",
                        http_status=None,
                        provider_post_id=None,
                        response_excerpt=f"unexpected response type: {type(resp).__name__}",
                    )
                    continue

                logger.info(
                    "BlueskyPublisher: posted | code_id=%d | uri=%s",
                    code_id,
                    uri,
                )
                db.record_publish_attempt(
                    code_id=code_id,
                    dry_run=False,
                    request_text=post_text,
                    status="success",
                    http_status=200,
                    provider_post_id=uri,
                    response_excerpt=None,
                )
                db.mark_published(code_id)
                published_count += 1
                self._last_post_time = time.time()

            except AtProtocolError as exc:
                # 429 or AtProtocol error — log excerpt, do NOT mark, stop cycle on 429
                status_code = getattr(exc, "status_code", None) or (
                    429 if "429" in str(exc) else 0
                )
                is_rate_limit = status_code == 429 or "429" in str(exc)
                excerpt = str(exc)[:RESPONSE_EXCERPT_MAX_CHARS]
                logger.warning(
                    "BlueskyPublisher: %s for code_id=%d: %s",
                    "rate_limit" if is_rate_limit else "atproto_error",
                    code_id,
                    excerpt,
                )
                db.record_publish_attempt(
                    code_id=code_id,
                    dry_run=False,
                    request_text=post_text,
                    status="rate_limited" if is_rate_limit else "atproto_error",
                    http_status=status_code if status_code else None,
                    provider_post_id=None,
                    response_excerpt=excerpt,
                )
                if is_rate_limit:
                    # Stop this cycle — do not continue posting further codes
                    break

            except Exception as exc:
                # Network-level or other client errors — log excerpt, do NOT mark
                excerpt = str(exc)[:RESPONSE_EXCERPT_MAX_CHARS]
                logger.error(
                    "BlueskyPublisher: network/client error for code_id=%d: %s",
                    code_id,
                    excerpt,
                )
                db.record_publish_attempt(
                    code_id=code_id,
                    dry_run=False,
                    request_text=post_text,
                    status="network_error",
                    http_status=None,
                    provider_post_id=None,
                    response_excerpt=excerpt,
                )
                # Continue to next code

        return published_count

    # ── Cold-start health check path (t_ff9c5090 Fix B) ─────────────────────────
    #
    # Cold-start health check must NOT be blocked by _last_post_time from the
    # same run_cycle's ordinary publish calls. We use a dedicated method with
    # _can_publish bypassed so the health check post always goes through.
    # The health check post still updates _last_post_time so subsequent
    # ordinary posts in the same cycle are correctly gated.

    def publish_health_check(self, code_id: int, post_text: str) -> tuple[bool, str | None]:
        """
        Publish the cold-start health check post with rate-limit bypass.

        Returns:
            (success, provider_post_id | None)
        """
        if config.PUBLISH_DRY_RUN:
            db.record_publish_attempt(
                code_id=code_id,
                dry_run=True,
                request_text=post_text,
                status="dry_run",
                http_status=None,
                provider_post_id=None,
                response_excerpt=None,
            )
            self._last_post_time = time.time()
            return True, None

        self._validate_credentials()
        client = self._ensure_session()
        if not self._session_initialized:
            self._login(client)

        try:
            resp = self._send_with_facets(client, post_text)
            uri: str | None = None
            if isinstance(resp, dict):
                uri = resp.get("uri")
            elif hasattr(resp, "uri") and resp.uri:
                uri = resp.uri

            if not uri:
                db.record_publish_attempt(
                    code_id=code_id,
                    dry_run=False,
                    request_text=post_text,
                    status="atproto_error",
                    http_status=None,
                    provider_post_id=None,
                    response_excerpt=f"unexpected response type: {type(resp).__name__}",
                )
                return False, None

            db.record_publish_attempt(
                code_id=code_id,
                dry_run=False,
                request_text=post_text,
                status="success",
                http_status=200,
                provider_post_id=uri,
                response_excerpt=None,
            )
            self._last_post_time = time.time()
            return True, uri

        except AtProtocolError as exc:
            status_code = getattr(exc, "status_code", None) or (
                429 if "429" in str(exc) else 0
            )
            is_rate_limit = status_code == 429 or "429" in str(exc)
            excerpt = str(exc)[:RESPONSE_EXCERPT_MAX_CHARS]
            db.record_publish_attempt(
                code_id=code_id,
                dry_run=False,
                request_text=post_text,
                status="rate_limited" if is_rate_limit else "atproto_error",
                http_status=status_code if status_code else None,
                provider_post_id=None,
                response_excerpt=excerpt,
            )
            return False, None

        except Exception as exc:
            excerpt = str(exc)[:RESPONSE_EXCERPT_MAX_CHARS]
            db.record_publish_attempt(
                code_id=code_id,
                dry_run=False,
                request_text=post_text,
                status="network_error",
                http_status=None,
                provider_post_id=None,
                response_excerpt=excerpt,
            )
            return False, None

    # ── Cold-start system-status health check path (t_bcb75587) ────────────────
    #
    # Distinct from ``publish_health_check`` above: this path is used
    # when the cold-start health check has NO real ``extracted_codes``
    # sample to attach (e.g. a brand-new DB on the very first cycle,
    # or one where every row fails ``_is_likely_redeem_code``). The
    # post is then a pure system-status stamp, not a code drop, and
    # must NOT be written to ``publish_attempts`` because:
    #
    #   1. ``publish_attempts.code_id`` is ``NOT NULL`` and has a
    #      foreign-key reference to ``extracted_codes(id)``.
    #   2. Writing a sentinel row (e.g. a fake ``extracted_codes``
    #      row representing "system health") would violate the
    #      "no HEALTH* synthetic code" contract that the
    #      SYNTHETIC_MARKERS regression test pins down.
    #
    # The post is therefore intentionally an audit-light path: the
    # only ground truth is the AT Protocol response (live) or the
    # boolean return (dry-run). The caller
    # (``main.py::_post_cold_start_health_check_if_first_success``)
    # gates the ``health_check_posted_v1`` flag on the same
    # success / provider_post_id rules as the sample path, so the
    # flag-flip semantics stay symmetric across the two paths.
    #
    # This path also bypasses ``_can_publish`` (no rate-limit check):
    # the cold-start health check is a one-shot operator signal, not
    # a regular publish, and the same operator-stamp cannot be
    # deferred behind a rate limit that was set by the cycle's own
    # ordinary publishes.

    def publish_health_check_status(self, post_text: str) -> tuple[bool, str | None]:
        """
        Publish a no-sample cold-start health check post.

        t_bcb75587: this is the fallback for the cold-start
        ``[Health Check OK]`` post when ``extracted_codes`` has no
        real sample to attach. The post is a pure system-status
        stamp; it deliberately does NOT carry a redeem code.

        Returns:
            ``(True, None)`` in dry-run mode (caller flips the
            ``health_check_posted_v1`` flag immediately).

            ``(True, provider_post_uri)`` in live mode on a
            successful ``client.send_post`` (caller flips the flag).

            ``(False, None)`` on any failure (caller does NOT flip
            the flag; the cycle's own ``pipeline_runs`` row carries
            the ground truth for that round, just like the
            code-based path's failure branch).

        Notes:
            * Does NOT write to ``publish_attempts``: there is no
              ``code_id`` to record against, and writing a sentinel
              would violate the "no HEALTH* synthetic code"
              contract. The ``request_text`` for this post is a
              pure status string, not a redeem code, so there is
              nothing to attribute the attempt to.
            * Does NOT consult ``_can_publish``: the system-status
              health check is a one-shot operator signal that must
              not be deferred behind a rate limit set by the same
              cycle's ordinary publishes.
            * Does update ``_last_post_time`` on success in live
              mode: subsequent ordinary publishes in the same
              cycle must still be rate-limit gated correctly.
        """
        if config.PUBLISH_DRY_RUN:
            logger.info(
                "Cold-start health check: dry-run status post "
                "(no extracted_codes sample available); "
                "no publish_attempts row written (no code_id); "
                "text_len=%d",
                len(post_text),
            )
            return True, None

        self._validate_credentials()
        client = self._ensure_session()
        if not self._session_initialized:
            self._login(client)

        try:
            resp = self._send_with_facets(client, post_text)
            uri: str | None = None
            if isinstance(resp, dict):
                uri = resp.get("uri")
            elif hasattr(resp, "uri") and resp.uri:
                uri = resp.uri

            if not uri:
                logger.warning(
                    "Cold-start health check (status path): "
                    "send_post returned unexpected type %s; "
                    "provider_post_id empty; NOT setting "
                    "health_check_posted_v1",
                    type(resp).__name__,
                )
                return False, None

            logger.info(
                "Cold-start health check (status path): posted | "
                "uri=%s | text_len=%d",
                uri,
                len(post_text),
            )
            self._last_post_time = time.time()
            return True, uri

        except AtProtocolError as exc:
            # Mirror publish_health_check's AtProtocolError branch:
            # we have no code_id to record against so the only
            # ground truth is the warning log + the (False, None)
            # return. The cycle's pipeline_runs row carries the
            # actual failure signal at the cycle level.
            status_code = getattr(exc, "status_code", None) or (
                429 if "429" in str(exc) else 0
            )
            excerpt = str(exc)[:RESPONSE_EXCERPT_MAX_CHARS]
            logger.warning(
                "Cold-start health check (status path): AT "
                "Protocol error (%s, status_code=%s): %s; "
                "NOT setting health_check_posted_v1",
                "rate_limit" if status_code == 429 else "atproto_error",
                status_code,
                excerpt,
            )
            return False, None

        except Exception as exc:  # noqa: BLE001 — observability must never break startup
            excerpt = str(exc)[:RESPONSE_EXCERPT_MAX_CHARS]
            logger.warning(
                "Cold-start health check (status path): network/"
                "client error: %s; NOT setting "
                "health_check_posted_v1",
                excerpt,
            )
            return False, None
