"""
Shared retry helper for the live-fetch web collectors.

Three of the collectors (``fandom_collector``, ``bahamut_collector``,
``wikiru_collector``) hit upstreams that occasionally hiccup with
``ConnectionError`` / ``ReadTimeout`` / ``RemoteDisconnected`` —
transient failures the 6-hour cycle would otherwise bubble up as a
``source_unavailable`` tag. A small bounded retry absorbs those blips
without thrashing the upstream.

The 博士 specified the backoff schedule (3s / 6s / 9s) and the
classification of retryable vs permanent errors:

  * Retryable transient errors: ``ConnectionError`` / ``ReadTimeout``
    / ``RemoteDisconnected`` (covered by the broad
    ``requests.ConnectionError`` + ``requests.Timeout`` /
    ``requests.exceptions.ChunkedEncodingError`` tuple below). HTTP
    status codes are intentionally NOT in this tuple — every
    non-2xx HTTP response is a permanent failure for our collectors
    (per task spec AC #4: "其他非 200 HTTP 狀態也不要被 transient
    retry 吃掉"). The collectors raise ``HTTPError`` without a
    ``response=`` so the retry helper sees ``status=None`` and goes
    straight to its permanent branch.
  * Permanent errors (no retry): HTTP 403 / 404 / 5xx / 429
    (propagated by the collectors without ``response=``), and any
    non-network exception raised by the call site (parser errors,
    JSON decode errors, etc.).
  * Max attempts: configurable via
    ``config.WEB_COLLECTOR_RETRY_MAX_ATTEMPTS`` (default 4 =
    initial try + 3 retries = 3 sleeps, which consumes the full
    (3s, 6s, 9s) backoff schedule on a worst-case all-transient
    path). The earlier default of 3 only consumed 2 sleeps; the 9s
    backoff was unreachable.

The helper is intentionally tiny — no thread pool, no exponential
backoff, no jitter. The collectors call it as a thin wrapper around
their HTTP fetch. Tests patch
``config.WEB_COLLECTOR_RETRY_BACKOFF_SECONDS`` to keep the suite
fast.

Why a helper instead of ``urllib3.util.retry.Retry``
-----------------------------------------------------
``urllib3.Retry`` is great for connection-level retries inside
``HTTPAdapter``, but it does not cover (a) the parser boundary for
Bahamut / Wikiru, or (b) the explicit split between transient and
permanent HTTP errors. A small explicit helper keeps those
decisions visible at the call site where the operator can read
them, and lets us unit-test the exact retry / no-retry behaviour
the spec demands.
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Optional, Tuple, Type, TypeVar

import requests

import config

logger = logging.getLogger(__name__)


# Transient (retryable) network-level exceptions raised by ``requests``.
#
# We catch the broad ``requests.ConnectionError`` superclass so that both the
# vanilla ``ConnectionError`` (DNS / refused / reset) and the urllib3-2.x
# re-raises (``ProtocolError`` / formerly ``RemoteDisconnected``) are covered
# with a single line. ``ReadTimeout`` covers partial reads; ``Timeout`` is
# the documented base for both connect + read timeouts. ``ChunkedEncodingError``
# is included because Fandom sometimes truncates the chunked transfer mid-page.
TRANSIENT_EXCEPTIONS: Tuple[Type[BaseException], ...] = (
    requests.ConnectionError,
    requests.Timeout,
    requests.ReadTimeout,
    requests.exceptions.ChunkedEncodingError,
)


T = TypeVar("T")


def _retry_backoff_schedule() -> tuple[float, ...]:
    """Return the (delay_1, delay_2, …) tuple in seconds.

    Reads ``config.WEB_COLLECTOR_RETRY_BACKOFF_SECONDS`` so tests can
    monkeypatch it. Falls back to the spec default (3, 6, 9).
    """
    sched = getattr(config, "WEB_COLLECTOR_RETRY_BACKOFF_SECONDS", (3.0, 6.0, 9.0))
    if not sched:
        return (3.0, 6.0, 9.0)
    return tuple(float(s) for s in sched)


def fetch_with_retry(
    fetch: Callable[[], T],
    *,
    label: str,
    max_attempts: Optional[int] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    """Call ``fetch()`` with bounded retry + backoff.

    Args:
        fetch: zero-arg callable that performs one attempt. It MUST
            raise either a transient exception (from
            ``TRANSIENT_EXCEPTIONS``) or an ``requests.HTTPError``.
            It may also raise a non-network exception (parser error,
            JSON decode error, ``ValueError``, etc.) — those
            propagate immediately because the upstream is not at fault.
        label: short human-readable tag used in log lines (e.g.
            ``"fandom_gl_api"``, ``"bahamut_thread"``).
        max_attempts: override for the global default
            (``config.WEB_COLLECTOR_RETRY_MAX_ATTEMPTS``, default
            ``4`` = initial try + 3 retries = 3 sleeps that consume
            the full (3s, 6s, 9s) backoff schedule). ``1`` means
            no retry.
        sleep_fn: seam for tests — defaults to ``time.sleep``.

    Returns:
        Whatever ``fetch()`` returns on success.

    Raises:
        The last transient exception if every attempt failed with a
        retryable network error. ``HTTPError`` propagates immediately
        on the first attempt — non-2xx HTTP responses are permanent
        failures under the task spec. Non-network exceptions (parser
        errors, JSON decode errors, ``ValueError``) propagate as-is
        so the caller can distinguish "upstream is broken" from
        "code is broken".
    """
    if max_attempts is None:
        # Default = 4 (initial try + 3 retries = 3 sleeps that
        # consume the full (3s, 6s, 9s) backoff schedule). The
        # config module exposes the same default — this fallback
        # only fires if ``config`` is mis-imported.
        max_attempts = int(getattr(config, "WEB_COLLECTOR_RETRY_MAX_ATTEMPTS", 4))
    max_attempts = max(1, int(max_attempts))
    backoff = _retry_backoff_schedule()

    last_exc: Optional[BaseException] = None
    for attempt in range(1, max_attempts + 1):
        try:
            return fetch()
        except requests.HTTPError as exc:
            # All non-2xx HTTP responses are permanent failures under
            # the task spec (AC #4: "其他非 200 HTTP 狀態也不要被
            # transient retry 吃掉"). The collectors raise without
            # ``response=`` so ``exc.response`` is None here in
            # practice, but we don't trust that — even an explicit
            # ``response=`` should not promote a non-2xx HTTP into a
            # retry. Surface a hard fail immediately.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            logger.warning(
                "fetch_with_retry: %s permanent HTTPError status=%s err=%s; not retrying",
                label, status, exc,
            )
            raise
        except TRANSIENT_EXCEPTIONS as exc:
            last_exc = exc
            logger.warning(
                "fetch_with_retry: %s transient %s attempt=%d/%d err=%s",
                label, type(exc).__name__, attempt, max_attempts, exc,
            )

        # If we have more attempts left, sleep according to schedule.
        if attempt < max_attempts:
            delay = backoff[min(attempt - 1, len(backoff) - 1)]
            if delay > 0:
                sleep_fn(delay)

    assert last_exc is not None
    raise last_exc


__all__ = [
    "TRANSIENT_EXCEPTIONS",
    "fetch_with_retry",
]
