"""
startup_identity.py — bounded, non-secret process startup build identity.

One source of truth for the per-process startup identity line emitted
by ``main.py:main()`` and ``scripts/run_pipeline_once.py``. The
identity record names an allowlisted release version, commit/build
ID, build timestamp, and active Bahamut provider. It is bounded and
sanitized against newline / control / oversized values, never
enumerates environment variables or secrets, and renders missing
fields as the literal ``unknown`` so a clean image without ``.git``
or any other metadata source works without aborting.

Acceptance contract (kanban t_0e2812e2)
--------------------------------------

  * One emission per process invocation — both
    ``main.main()`` and ``scripts.run_pipeline_once.main()`` call
    ``emit_startup_identity_once(...)`` exactly once at the top of
    their bodies; repeated ``run_cycle()`` calls do NOT re-emit.
  * All fields come from an allowlist. The module reads from
    ``config`` only; it never iterates ``os.environ`` or imports
    credential-bearing modules.
  * Field values are bounded (max 64 characters each), stripped of
    ASCII control bytes and embedded newlines, and replaced with
    ``unknown`` if empty / None / oversized.
  * The whole line is bounded at ``_MAX_LINE_LENGTH`` (256 chars)
    after construction, so a maliciously long field cannot produce
    an unbounded log line.
  * Release provenance: the runtime values for ``release_version``,
    ``commit_id``, and the legacy-named ``build_timestamp`` field resolve
    from explicit allowlisted env overrides first, then the bounded generated
    ``release_identity.json`` artifact, then ``unknown``. In the manifest,
    ``build_timestamp`` is the deterministic source-commit timestamp—not the
    NAS image rebuild time. Runtime never reaches into ``.git``.

The module is intentionally side-effect-isolated:

  * The only side effect is a single ``logger.info(...)`` call via
    the supplied logger (or a module-level default logger named
    ``startup_identity``).
  * The idempotency guard is a process-local boolean; pytest
    tests reset it via the ``_reset_emitted_for_tests()`` helper.

Non-goals
---------

  * We never enumerate, dump, or log environment variables, tokens,
    credentials, or arbitrary secret-like data.
  * We never crash on missing metadata. Missing field → ``unknown``.
  * We never expose the release version of any dependency.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
from typing import Optional

import config

# ── Boundedness / sanitization constants ──────────────────────────────────────

# Per-field length cap. Long enough for a real semantic commit id
# (40 chars hex), a SemVer release (15 chars max), a build timestamp
# (20 chars), and an OCI provider tag (16 chars) — short enough that
# an injected CRLF / oversized value cannot blow up a single log
# line.
_MAX_FIELD_LENGTH: int = 64

# Whole-line cap. After construction the line is truncated to this
# bound so even a composition error (e.g. an upstream constant
# returning a 1 MiB string) cannot produce an unbounded log line.
_MAX_LINE_LENGTH: int = 256

# Control / newline / null byte class. We strip everything in the
# printable-ASCII / common-Unicode whitespace boundary below 0x20
# except space (0x20), and explicitly kill 0x7F (DEL). Tab (0x09)
# and LF (0x0A) / CR (0x0D) are stripped outright — a tab in the
# middle of a field would let an attacker split the line and inject
# a second log record that an aggregator could mistake for a
# distinct event.
_CONTROL_CHARS_RE: "re.Pattern[str]" = re.compile(
    r"[\x00-\x08\x0a-\x1f\x7f]"
)
# Whitespace collapse for embedded runs (keeps readability without
# opening a vertical-tab / form-feed injection vector).
_WHITESPACE_RUN_RE: "re.Pattern[str]" = re.compile(r"\s+")

# Literal rendered when a field is missing / empty / oversized.
_UNKNOWN: str = "unknown"

# Generated during release preparation and copied into the clean release
# artifact. Runtime resolution is anchored to this module, not the process CWD.
_DEFAULT_MANIFEST_PATH = Path(__file__).with_name("release_identity.json")
_MANIFEST_MAX_BYTES: int = 4096
_MANIFEST_SCHEMA_VERSION: int = 1
_MANIFEST_FIELDS = frozenset({"release_version", "commit_id", "build_timestamp"})
_MANIFEST_KEYS = _MANIFEST_FIELDS | {"schema_version", "timestamp_kind"}
_MANIFEST_PATTERNS = {
    "release_version": re.compile(
        r"^v?[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?$"
    ),
    "commit_id": re.compile(r"^[0-9a-f]{40}$"),
    "build_timestamp": re.compile(
        r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}(?:Z|[+-][0-9]{2}:[0-9]{2})$"
    ),
}


# ── Logging surface ───────────────────────────────────────────────────────────

# Dedicated logger so the identity line has a stable name in log
# aggregators. The same name is used by ``main`` and
# ``scripts.run_pipeline_once`` (they call the helper and pass
# their own logger, but the default for callers that do not pass
# one is this name).
_logger: logging.Logger = logging.getLogger("startup_identity")

# Stable, exact log line prefix used by tests and operators to
# grep the identity record out of the log stream.
_IDENTITY_PREFIX: str = "[startup-identity]"


# ── Idempotency guard ────────────────────────────────────────────────────────
#
# This module-level flag guarantees ONE emission per process
# invocation. ``main.main()`` and ``scripts.run_pipeline_once.main()``
# each call ``emit_startup_identity_once`` exactly once at the top of
# their body. Repeated ``run_cycle()`` calls do NOT call the helper
# again, but if a future code path calls it a second time within the
# same process, the guard makes the second call a no-op so the log
# shows exactly one identity line per process.
_emitted_this_process: bool = False


# ── Field allowlist ──────────────────────────────────────────────────────────
#
# Each entry is ``(field_name, env_var, config_attr, allowlist_pattern)``.
#
#   * ``env_var`` / ``config_attr`` — explicit compatibility overrides.
#   * generated manifest            — normal clean-release provenance source.
#   * ``unknown``                   — malformed/missing metadata fallback.
#   * ``allowlist_pattern``  — final shape gate. Even if both env and
#                              config are populated we still drop anything
#                              that does not match this regex, because the
#                              value crosses a log boundary into a third
#                              party we do not control (aggregator /
#                              Telegram / GitHub comment).

_ALLOWED_FIELDS: tuple[tuple[str, str, str, str], ...] = (
    # release_version: semver-ish; allow alphanumeric, dot, dash, plus.
    (
        "release_version",
        "R1999_RELEASE_VERSION",
        "R1999_RELEASE_VERSION",
        r"^[A-Za-z0-9._+\-]{0,64}$",
    ),
    # commit_id: hex sha1/sha256 OR the placeholder ``unknown``.
    (
        "commit_id",
        "R1999_GIT_COMMIT",
        "R1999_GIT_COMMIT",
        r"^[A-Za-z0-9._\-]{0,64}$",
    ),
    # build_timestamp: ISO-8601 compact (2026-07-29T23:14:00Z).
    (
        "build_timestamp",
        "R1999_BUILD_TIMESTAMP",
        "R1999_BUILD_TIMESTAMP",
        r"^[A-Za-z0-9.:T+\-]{0,32}$",
    ),
    # provider: a documented, public tag — only the values we ship.
    # Anything not on the allowlist falls through to ``unknown`` so
    # an attacker cannot poison the line with a malicious tag.
    # The allowlist is the literal set of documented providers
    # (``jina_reader`` / ``desktop_html``) — not a regex shape, so
    # an attacker cannot sneak in ``openai`` / ``curl`` / ``rsync``
    # etc. that happen to match a permissive character class.
    (
        "provider",
        "BAHAMUT_FETCH_PROVIDER",
        "BAHAMUT_FETCH_PROVIDER",
        r"^(?:jina_reader|desktop_html|unknown)$",
    ),
)


# ── Internal helpers ──────────────────────────────────────────────────────────


def _sanitize(value: object) -> str:
    """Sanitize a raw field value to a bounded, printable string.

    Order of operations:

      1. ``None`` / empty → ``_UNKNOWN``.
      2. Coerce to ``str``; if ``str(value)`` raises (e.g. a custom
         object with a buggy ``__str__``), return ``_UNKNOWN``.
      3. Strip control bytes (anything < 0x20 except space, plus
         0x7F DEL). Newlines are stripped here so an injected
         CRLF cannot split the log line.
      4. Collapse runs of whitespace (defense in depth against
         embedded form-feed / vertical-tab sequences the control
         regex might miss on a future Python widening of
         ``string.whitespace``).
      5. Truncate to ``_MAX_FIELD_LENGTH`` after a final
         ``strip()``; anything beyond the cap is dropped.
      6. Return ``""`` if the post-trim string is empty (caller
         maps ``""`` to ``_UNKNOWN``).

    The function is intentionally pure: it never logs, never
    reaches into ``os.environ``, never touches ``config``. Tests
    pin its behavior with synthetic adversarial inputs.
    """
    if value is None:
        return ""
    try:
        s = str(value)
    except Exception:
        return ""
    if not s:
        return ""
    # Strip control bytes (including LF / CR / TAB / VT / FF / NUL /
    # DEL) but keep printable characters and spaces.
    s = _CONTROL_CHARS_RE.sub("", s)
    # Collapse embedded whitespace runs to a single space.
    s = _WHITESPACE_RUN_RE.sub(" ", s).strip()
    if not s:
        return ""
    if len(s) > _MAX_FIELD_LENGTH:
        s = s[:_MAX_FIELD_LENGTH].rstrip()
    return s


def _coerce_field(
    env_value: Optional[str],
    config_value: object,
    manifest_value: object,
    allowlist: "re.Pattern[str]",
) -> str:
    """Resolve one field's value with the documented priority chain.

    Priority order:

      1. Explicit ``env_value`` / compatibility ``config_value``.
      2. Generated release ``manifest_value``.
      3. ``_UNKNOWN``.

    The literal ``unknown`` Docker/config sentinel is treated as absent.

    Whichever non-empty value wins is sanitized and then matched
    against ``allowlist``. A value that does not match the
    allowlist (after sanitization) is dropped to ``_UNKNOWN`` so a
    maliciously crafted env var cannot inject characters the line
    format does not expect.

    The function never raises; missing / malformed input is the
    same as no input.
    """
    # Docker ARG defaults use the literal ``unknown``. Treat that sentinel
    # as absent so a generated clean-release manifest can supply the value.
    # A non-empty explicit/config value remains authoritative even if malformed:
    # malformed overrides fail closed to ``unknown`` rather than silently using
    # a lower-priority manifest value.
    raw: object = manifest_value
    for candidate in (config_value, env_value):
        sanitized_candidate = _sanitize(candidate)
        if sanitized_candidate and sanitized_candidate != _UNKNOWN:
            raw = candidate
    sanitized = _sanitize(raw)
    if not sanitized:
        return _UNKNOWN
    if not allowlist.match(sanitized):
        return _UNKNOWN
    return sanitized


def _truncate_line(line: str) -> str:
    """Cap the final identity line at ``_MAX_LINE_LENGTH``.

    Defense in depth: even if a future field bypasses the
    per-field cap (e.g. by adding a new field above the cap) the
    whole-line bound keeps the log well-formed.
    """
    if len(line) <= _MAX_LINE_LENGTH:
        return line
    return line[: _MAX_LINE_LENGTH - 3] + "..."


def _load_release_manifest(
    manifest_path: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """Load a bounded generated manifest without ever raising.

    The file is release metadata, not configuration. Its exact schema and
    field shapes are validated; malformed, extra-key, or oversized files behave
    exactly like a missing manifest.
    """
    path = Path(manifest_path) if manifest_path is not None else _DEFAULT_MANIFEST_PATH
    try:
        payload = path.read_bytes()
        if len(payload) > _MANIFEST_MAX_BYTES:
            return {}
        decoded = json.loads(payload.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    if not isinstance(decoded, dict) or set(decoded) != _MANIFEST_KEYS:
        return {}
    if (
        decoded.get("schema_version") != _MANIFEST_SCHEMA_VERSION
        or decoded.get("timestamp_kind") != "source_commit"
    ):
        return {}
    for key, pattern in _MANIFEST_PATTERNS.items():
        value = decoded.get(key)
        if not isinstance(value, str) or _sanitize(value) != value:
            return {}
        if not pattern.fullmatch(value):
            return {}
    return {key: decoded[key] for key in _MANIFEST_FIELDS}


# ── Public API ───────────────────────────────────────────────────────────────


def build_identity_record(
    *,
    env: Optional[dict[str, str]] = None,
    manifest_path: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """Construct the startup identity record.

    Returns a ``dict`` with keys ``release_version``,
    ``commit_id``, ``build_timestamp``, and ``provider``. Every
    value is sanitized, bounded, allowlisted, and defaults to
    ``_UNKNOWN``.

    Parameters
    ----------
    env: dict[str, str] | None
        Optional explicit environment override (used by tests and
        by future callers that want to inject specific values).
        When ``None`` we read from ``os.environ`` for the
        documented ``R1999_*`` / ``BAHAMUT_FETCH_PROVIDER`` keys
        only — the function NEVER iterates the full environment.

    Returns
    -------
    dict[str, str]
        A new dict. Mutating it does not affect any cached state.
    """
    env_view = env if env is not None else os.environ
    manifest = _load_release_manifest(manifest_path)

    record: dict[str, str] = {}
    for field_name, env_var, config_attr, pattern in _ALLOWED_FIELDS:
        env_value = env_view.get(env_var, "")
        config_value = getattr(config, config_attr, "")
        manifest_value = manifest.get(field_name, "")
        allowlist = re.compile(pattern)
        record[field_name] = _coerce_field(
            env_value, config_value, manifest_value, allowlist
        )
    return record


def format_identity_line(record: dict[str, str]) -> str:
    """Format an identity record dict as the bounded log line.

    Output shape (bounded at ``_MAX_LINE_LENGTH``):

        [startup-identity] release_version=<v> commit_id=<c> build_timestamp=<b> provider=<p>

    The function is pure: no I/O, no logging, no global state. It
    exists separately so tests can assert the exact rendered line
    and the bounded length without going through the logger.
    """
    parts: list[str] = []
    # Field order is fixed (matches _ALLOWED_FIELDS) so operators
    # can grep / parse the line with a stable column order.
    for field_name, _env, _cfg, _pat in _ALLOWED_FIELDS:
        value = record.get(field_name, _UNKNOWN)
        if not isinstance(value, str) or not value:
            value = _UNKNOWN
        parts.append(f"{field_name}={value}")
    line = f"{_IDENTITY_PREFIX} " + " ".join(parts)
    return _truncate_line(line)


def emit_startup_identity_once(
    logger: Optional[logging.Logger] = None,
    *,
    env: Optional[dict[str, str]] = None,
) -> str:
    """Emit the startup identity line exactly once per process.

    Returns the rendered line so callers (and tests) can inspect
    the exact string. The first call within a process performs
    the ``logger.info`` emission; subsequent calls within the same
    process return the cached line WITHOUT emitting again, so the
    log shows exactly one identity line per process regardless of
    how many ``run_cycle()`` invocations happen afterwards.

    Parameters
    ----------
    logger: logging.Logger | None
        Optional logger. When ``None`` we use the module-level
        ``startup_identity`` logger. Callers (e.g. ``main.py``)
        pass their own logger so the record appears under their
        normal logging namespace (``main``, ``run_pipeline_once``)
        in addition to the dedicated ``startup_identity`` logger
        — passing a custom logger does NOT bypass the idempotency
        guard. The guard is keyed on the process, not the logger.
    env: dict[str, str] | None
        Optional env override (see ``build_identity_record``).
    """
    global _emitted_this_process

    record = build_identity_record(env=env)
    line = format_identity_line(record)

    if _emitted_this_process:
        return line

    target_logger = logger if logger is not None else _logger
    target_logger.info(line)
    _emitted_this_process = True
    return line


def _reset_emitted_for_tests() -> None:
    """Reset the per-process idempotency guard.

    Test-only helper. Production code never calls this — the
    guard is intended to be set once per process and then never
    cleared. Tests use it to assert the ``once`` semantics
    cleanly: emit, reset, emit-again, reset, etc.
    """
    global _emitted_this_process
    _emitted_this_process = False