"""
R1999 Code Bot v2 — SQLite storage layer.

Handles initialisation, migration, upserts, dedup and expiry queries.
All write operations are idempotent (INSERT OR IGNORE / ON CONFLICT).
"""

from __future__ import annotations
import json
import logging
import re
import sqlite3
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

import config


logger = logging.getLogger(__name__)


def _now() -> datetime:
    """Return current UTC datetime. Replace with a frozen mock in tests."""
    return datetime.now(timezone.utc)


def _conn_path() -> str:
    """Return the absolute path to the DB, ensuring the parent directory exists."""
    path = config.DB_PATH
    parent = os.path.dirname(path)
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)
    return path


def get_connection() -> sqlite3.Connection:
    """Open a connection (WAL mode for concurrent safety)."""
    conn = sqlite3.connect(_conn_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db():
    """Initialise the schema from schema.sql.

    t_2b0f061a: also runs idempotent ``ALTER TABLE`` migrations for any
    columns added after the initial schema. This is required because the
    cold-start baseline suppression columns (``publish_state`` /
    ``publish_suppressed_reason``) were added long after the bot was
    first deployed; production DBs may have many ``extracted_codes`` rows
    that need the new columns to be added without a destructive schema
    rebuild.

    Migration policy:
      * ``schema.sql`` declares the *desired* (new) shape — used for fresh
        DBs.
      * For existing DBs, ``init_db()`` detects missing columns via
        ``PRAGMA table_info`` and adds them with ``ALTER TABLE ... DEFAULT
        'new'`` (backwards-compatible — every existing row is
        immediately publishable, which is the safe default).
      * All ``ALTER TABLE`` statements are wrapped in a try/except so
        the call is idempotent and never raises if the column already
        exists on a freshly-created DB. SQLite returns an ``OperationalError``
        with a "duplicate column" message; we treat that as success.
    """
    schema_path = os.path.join(os.path.dirname(__file__), "schema.sql")
    with open(schema_path, "r", encoding="utf-8") as f:
        ddl = f.read()
    conn = get_connection()
    conn.executescript(ddl)
    conn.commit()

    # ── t_2b0f061a: idempotent migrations for columns added after the
    # initial schema. Fresh DBs already have these columns (from
    # schema.sql's CREATE TABLE), so PRAGMA table_info is the source of
    # truth for "does this column exist?".
    _ensure_column(
        conn,
        table="extracted_codes",
        column="publish_state",
        ddl="ALTER TABLE extracted_codes ADD COLUMN publish_state TEXT NOT NULL DEFAULT 'new'",
    )
    _ensure_column(
        conn,
        table="extracted_codes",
        column="publish_suppressed_reason",
        ddl="ALTER TABLE extracted_codes ADD COLUMN publish_suppressed_reason TEXT NULL",
    )

    conn.commit()
    conn.close()

def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    """
    Idempotently add a column to ``table`` if it does not already exist.

    SQLite has no ``ADD COLUMN IF NOT EXISTS`` so we read
    ``PRAGMA table_info`` and only run the DDL when the column is missing.
    The ``ALTER TABLE`` is wrapped in a try/except as belt-and-suspenders
    against concurrent init / partial state.
    """
    cur = conn.execute(f"PRAGMA table_info({table})")
    existing = {row[1] for row in cur.fetchall()}
    if column in existing:
        return
    try:
        conn.execute(ddl)
    except sqlite3.OperationalError as exc:  # pragma: no cover — race / leftover
        # Surface unexpected errors but treat "duplicate column" as benign.
        if "duplicate column" not in str(exc).lower():
            raise


# ── app_settings (t_f8b16b11 F3) ─────────────────────────────────────────────
# Key/value table for one-shot operator-facing markers that must survive
# container restarts. Use cases: "first-run health check has been published",
# future feature flags, etc. The schema enforces key uniqueness; we do an
# UPSERT-by-key here so writes are idempotent across process restarts.

def get_setting(key: str, default: str | None = None) -> str | None:
    """
    Read a string value from ``app_settings``. Returns ``default`` (None
    by default) if the key is absent.
    """
    conn = get_connection()
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = ?", (key,)
    ).fetchone()
    conn.close()
    if row is None:
        return default
    return row[0]


def set_setting(key: str, value: str) -> None:
    """
    Write a string value to ``app_settings``. UPSERT semantics: creates
    the row on first write, updates in place thereafter. The
    ``updated_at`` column is refreshed on every call.
    """
    conn = get_connection()
    conn.execute(
        """
        INSERT INTO app_settings (key, value, updated_at)
        VALUES (?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(key) DO UPDATE SET
            value = excluded.value,
            updated_at = CURRENT_TIMESTAMP
        """,
        (key, value),
    )
    conn.commit()
    conn.close()


def get_raw_posts_since(since: str, platform: str = None, server: str = None) -> list:
    """Fetch raw posts newer than a given timestamp (isoformat)."""
    conn = get_connection()
    parts = ["SELECT * FROM raw_posts WHERE created_at >= ?"]
    params = [since]
    if platform:
        parts.append("AND platform = ?")
        params.append(platform)
    if server:
        parts.append("AND server = ?")
        params.append(server)
    parts.append("ORDER BY created_at DESC")
    rows = conn.execute(" ".join(parts), params).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── coarse_filter_results ────────────────────────────────────────────────────

def upsert_coarse_filter_result(
    post_id: str,
    score: int,
    signals: list,
    passed: bool,
):
    """Insert or update coarse filter result for a post."""
    conn = get_connection()
    conn.execute(
        """
        INSERT OR REPLACE INTO coarse_filter_results
            (post_id, score, signals, passed, evaluated_at)
        VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
        """,
        (post_id, score, json.dumps(signals, ensure_ascii=False), int(passed)),
    )
    conn.commit()
    conn.close()


def get_coarse_filter_passed_since(since: str) -> list:
    """Return coarse-filter-passed post ids along with their text and metadata."""
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT rp.*, cfr.score, cfr.signals
        FROM raw_posts rp
        JOIN coarse_filter_results cfr ON rp.id = cfr.post_id
        WHERE cfr.passed = 1
          AND rp.fetched_at >= ?
        ORDER BY rp.created_at DESC
        """,
        (since,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── extracted_codes ──────────────────────────────────────────────────────────

# Compiled regexes for expiry parsing (module-level, compiled once).
_RE_ISO       = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")        # YYYY-MM-DD
_RE_SLASH_Y   = re.compile(r"^(\d{4})/(\d{1,2})/(\d{1,2})$")       # YYYY/M/D
_RE_SLASH_MD  = re.compile(r"^(\d{1,2})/(\d{1,2})$")                # M/D  (current or next year)
_RE_DASHES    = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")        # same as ISO, already covered
# Composite-hint splitter. Splits a multi-date hint like "5/25 4/26" or
# "5/25~5/31" on whitespace, tilde, comma, en-dash, em-dash. We intentionally
# do NOT split on bare "-" because that would mangle YYYY-MM-DD tokens; the
# composite path runs only after the single-date branches have failed to
# match, so an ISO date has already been handled by the time we reach here.
_COMPOSITE_SEP = re.compile(r"[\s,~–—]+")
# Range sub-splitter for a single token like "5/25-5/31" (NOT YYYY-MM-DD
# because that branch has already consumed the token). Only consulted when
# the token contains "-" but did not match the ISO/YMD patterns.
_COMPOSITE_RANGE_SEP = re.compile(r"-")
# Sentinel values.
_HINT_NEVER   = frozenset({"never", "無期限", "無限期", "no expiry", "永久", "无限期"})
_HINT_UNKNOWN = frozenset({"-", "", "unknown", "none"})


# Bahamut canonical thread URL (set by config). The legacy collector used to
# fetch ``REDEEM_CODE_THREAD + "&last=1"`` as a second request; the
# SeSe-maintained first-floor-only collector (commit 3495908) does not.
# The defensive guard in ``upsert_raw_post`` below rejects any URL whose
# query string contains ``&last=1`` / ``?last=1`` so that even if a future
# refactor accidentally re-introduces the extra fetch, the ghost rows
# cannot enter the pipeline.
#
# Pattern is intentionally narrow — we only flag the known-legacy tail-page
# parameter. A bare ``last=`` (e.g. inside a path) is left alone.
_LAST1_URL_RE = re.compile(r"[?&]last=1(?:&|$)")


def is_bahamut_last1_url(url: Optional[str]) -> bool:
    """True iff ``url`` is a Bahamut thread fetch with the legacy ``&last=1`` tail-page param.

    Returns False for None, empty, or any URL that does not match the
    ``&last=1`` / ``?last=1`` pattern. Used by the defense-in-depth guard
    in ``upsert_raw_post`` to refuse inserting ghost rows that the legacy
    extra-fetch would have produced.
    """
    if not url:
        return False
    return bool(_LAST1_URL_RE.search(url))


def _parse_single_date_token(token: str) -> datetime | None:
    """Parse a single date token to a timezone-aware datetime at 23:59:59 UTC, or None.

    Accepts the three single-date formats handled by ``parse_expiry_hint``:
      * YYYY-MM-DD
      * YYYY/M/D
      * M/D   (current year only)

    Invalid calendar dates (e.g. 2/30) and unparseable tokens return None —
    they do not raise. Used by the composite-hint path so the splitter can
    skip non-date tokens gracefully.
    """
    token = token.strip()
    if not token:
        return None

    m = _RE_ISO.match(token)
    if m:
        try:
            return datetime(
                int(m.group(1)), int(m.group(2)), int(m.group(3)),
                23, 59, 59, tzinfo=timezone.utc,
            )
        except ValueError:
            return None

    m = _RE_SLASH_Y.match(token)
    if m:
        try:
            return datetime(
                int(m.group(1)), int(m.group(2)), int(m.group(3)),
                23, 59, 59, tzinfo=timezone.utc,
            )
        except ValueError:
            return None

    m = _RE_SLASH_MD.match(token)
    if m:
        now = _now()
        try:
            return datetime(
                now.year, int(m.group(1)), int(m.group(2)),
                23, 59, 59, tzinfo=timezone.utc,
            )
        except ValueError:
            return None

    return None


def _parse_composite_expiry_tokens(hint: str) -> list[datetime]:
    """Split a composite expiry hint like ``5/25 4/26`` or ``5/25~5/31`` and
    return all successfully-parsed date tokens as a list of UTC datetimes.

    Splitting rules (chosen from observed live LLM outputs):
      * Whitespace, tilde ``~``, comma ``,``, en-dash ``–``, em-dash ``—`` are
        all treated as token separators.
      * Tokens containing a bare ``-`` (e.g. ``5/25-5/31``) are sub-split on
        the last ``-`` so a range like ``5/25-5/31`` is read as ``5/25`` and
        ``5/31``. YYYY-MM-DD tokens are NOT reached here because the
        single-date branches above consume them first.
      * Tokens that are not parseable as dates (e.g. ``4:00``, ``PM``) are
        skipped silently — they do not disqualify the whole hint.

    Order is preserved as parsed (i.e. left-to-right of the original hint).
    The caller decides which date to use as the expiry.
    """
    if not hint:
        return []

    raw_tokens = _COMPOSITE_SEP.split(hint)
    parsed: list[datetime] = []
    for tok in raw_tokens:
        tok = tok.strip()
        if not tok:
            continue
        dt = _parse_single_date_token(tok)
        if dt is not None:
            parsed.append(dt)
            continue
        # Range sub-splitter: "5/25-5/31" is two M/D tokens, not a single
        # malformed date. Only reached when the token contains "-" but did
        # not match the single-date patterns (so YYYY-MM-DD has already
        # been handled upstream).
        if "-" in tok:
            head, tail = tok.rsplit("-", 1)
            dt_head = _parse_single_date_token(head)
            dt_tail = _parse_single_date_token(tail)
            if dt_head is not None and dt_tail is not None:
                parsed.append(dt_head)
                parsed.append(dt_tail)
    return parsed


def parse_expiry_hint(hint: str) -> str | None:
    """
    Parse a human-readable expiry hint into an ISO-8601 timestamp.

    Returns None when:
      - hint is absent / empty / unknown sentinel
      - the date cannot be parsed into a valid calendar date

    Conservative policy: when the parsed date is unambiguously in the past
    (before today), return the *actual past timestamp* so the existing
    ``ec.expiry_parsed > datetime('now')`` filter in ``get_unpublished_codes``
    excludes the code from the publish queue. Returning None would collide
    with the "never" / unknown-sentinel semantics (where NULL = no expiry
    info = always publishable) and let past codes silently re-enter the queue.
    For ambiguous M/D-without-year hints, use the current year only — do NOT
    auto-advance to the next year. If the current-year M/D is in the past, the
    code is treated as expired and excluded from the publish queue.

    Composite hint policy
    ---------------------
    Some live LLM outputs emit more than one date in a single ``expiry_hint``
    field, e.g. ``"5/25 4/26"`` (two separate events referenced in the same
    post) or ``"5/25~5/31"`` (a date range). The single-date branches above
    do not match these strings (anchored regexes), so without composite
    handling they would fall through to ``None`` — letting past dates sit
    in the publish queue forever.

    We apply a *most-conservative* policy: split the hint into date tokens
    and parse each individually. Then:
      * If ANY token resolves to a past timestamp, return the most-recent
        past timestamp (closest to now). This guarantees that an expired
        date anywhere in the hint excludes the code — the row never gets
        published.
      * If all tokens resolve to future timestamps, return the LATEST
        (i.e. the actual expiry of a range like ``5/25~5/31`` or the most
        permissive future date for a multi-event post).
      * If no token parses at all, fall through to ``None`` (same as the
        pre-existing unparseable path).

    The explicit goal is: **expired codes must not be silently treated as
    permanently publishable due to a composite hint.** This is the audit
    requirement (t_ca338fc7 B1).

    Supported formats
    ----------------
    ============================  ===========================
    Format                         Example
    ============================  ===========================
    ISO 8601                       ``2025-05-25``
    Slash with year                ``2025/5/25``
    Month/Day (no year)            ``5/25``  → 2025-05-25 (past if <= now)
    Composite (space-separated)    ``5/25 4/26``  → most conservative
    Composite (tilde range)        ``5/25~5/31``  → 5/31 (or past)
    Composite (hyphen range)       ``5/25-5/31``  → 5/31 (or past)
    Sentinel                       ``never``, ``-``
    ============================  ===========================
    """
    if not hint:
        return None
    hint = str(hint).strip()

    if hint in _HINT_UNKNOWN or hint.lower() in _HINT_UNKNOWN:
        return None
    if hint in _HINT_NEVER or hint.lower() in _HINT_NEVER:
        # Sentinel "never" — leave expiry_parsed as NULL (NULL = never expires in queries)
        return None

    # ── YYYY-MM-DD ────────────────────────────────────────────────────────────
    m = _RE_ISO.match(hint)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            dt = datetime(int(year), int(month), int(day), 23, 59, 59, tzinfo=timezone.utc)
        except ValueError:
            return None
        # Past dates: return the actual past timestamp (not None) so the
        # ``ec.expiry_parsed > datetime('now')`` filter in
        # ``get_unpublished_codes`` naturally excludes them. Returning None
        # would collide with the "never" sentinel semantics and let
        # expired codes silently re-enter the publish queue.
        return dt.isoformat()

    # ── YYYY/M/D ─────────────────────────────────────────────────────────────
    m = _RE_SLASH_Y.match(hint)
    if m:
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            dt = datetime(int(year), int(month), int(day), 23, 59, 59, tzinfo=timezone.utc)
        except ValueError:
            return None
        # See YYYY-MM-DD branch above for the rationale.
        return dt.isoformat()

    # ── M/D (no year) — current year only; past dates are expired ─────────
    # Policy: M/D always resolves to the *current* year. If that date is in the
    # past, the code is treated as expired and excluded from the publish queue.
    # We do NOT auto-advance to next year: a past-date M/D is exactly the kind
    # of code we should refuse to re-publish, not silently re-activate.
    m = _RE_SLASH_MD.match(hint)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        now = _now()
        try:
            dt = datetime(now.year, month, day, 23, 59, 59, tzinfo=timezone.utc)
        except ValueError:
            # Invalid calendar date (e.g. 2/30). Treat as unparseable.
            return None
        # Return the actual past timestamp (not None) so the existing
        # expiry_parsed filter naturally excludes it. See YYYY-MM-DD
        # branch above for the rationale on avoiding None.
        return dt.isoformat()

    # ── Composite hint: multiple date tokens (e.g. "5/25 4/26", "5/25~5/31") ─
    # The three single-date branches above are anchored (^...$) so they cannot
    # match strings with embedded whitespace, tildes, or ranges. We hit this
    # path only when the hint genuinely contains more than one date token —
    # the live LLM has been observed to emit e.g. "5/25 4/26" (two events in
    # the same post) and "5/25~5/31" (a range). Apply the most-conservative
    # policy documented above.
    composite = _parse_composite_expiry_tokens(hint)
    if composite:
        now = _now()
        past = [d for d in composite if d <= now]
        if past:
            # Any past date triggers expired. Return the most-recent past
            # timestamp (closest to now) so the filter in
            # get_unpublished_codes excludes the row.
            return max(past).isoformat()
        # All future dates — return the latest, which is the actual expiry
        # of a range or the most permissive date in a multi-event post.
        return max(composite).isoformat()

    return None


def insert_extracted_code(
    post_id: str,
    code: str,
    server: str,
    reward_description: str = None,
    expiry_hint: str = None,
    code_in_image: bool = False,
    confidence: float = None,
    source_url: str = None,
    publish_state: str | None = None,
    publish_suppressed_reason: str | None = None,
) -> bool:
    """Insert an extracted code. Returns True if inserted, False if duplicate.

    t_2b0f061a: the ``publish_state`` and ``publish_suppressed_reason`` kwargs
    let the caller tag a row as ineligible for the publish queue at insert
    time. Default behaviour is unchanged — both default to ``None`` which
    resolves to ``publish_state='new'`` (publishable) and a NULL reason.
    This is the backwards-compatible path used by every existing call site
    (Step 5 LLM extraction, resume Layer 2, manual operator inserts).

    The cold-start baseline suppression path is the only caller that
    passes a non-default value (see ``main.py`` run_cycle / Step 5 /
    resume Layer 2): when the Bahamut checkpoint was None at the start
    of the cycle, codes from Bahamut synthetic posts are inserted with
    ``publish_state='baseline_suppressed'`` and
    ``publish_suppressed_reason='bahamut_cold_start_baseline'``.

    The ``code + server`` unique index still applies; passing
    ``publish_state='baseline_suppressed'`` on a duplicate insert simply
    has no effect (the duplicate is rejected, the original row's
    publish_state is preserved).
    """
    # Parse expiry_hint to populate expiry_parsed column so that
    # get_unpublished_codes() / mark_expired_codes() can filter correctly.
    expiry_parsed = parse_expiry_hint(expiry_hint) if expiry_hint else None
    # Backwards-compatible default: 'new' = publishable. Explicit
    # 'baseline_suppressed' or other sentinel values are written verbatim.
    effective_state = publish_state if publish_state is not None else "new"
    conn = get_connection()
    try:
        conn.execute(
            """
            INSERT INTO extracted_codes
                (post_id, code, server, reward_description, expiry_hint,
                 expiry_parsed, code_in_image, confidence, source_url,
                 publish_state, publish_suppressed_reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (post_id, code, server, reward_description, expiry_hint,
             expiry_parsed, int(code_in_image), confidence, source_url,
             effective_state, publish_suppressed_reason),
        )
        conn.commit()
        inserted = True
    except sqlite3.IntegrityError:
        inserted = False  # duplicate (code + server unique)
    conn.close()
    return inserted


def mark_published(code_id: int):
    """Mark a code as published."""
    conn = get_connection()
    conn.execute(
        "UPDATE extracted_codes SET published = 1, published_at = CURRENT_TIMESTAMP WHERE id = ?",
        (code_id,),
    )
    conn.commit()
    conn.close()


def get_unpublished_codes() -> list:
    """Return codes not yet published, ordered by extraction time.

    t_2b0f061a: also excludes rows where ``publish_state != 'new'``
    (e.g. ``'baseline_suppressed'`` from a Bahamut cold-start snapshot).
    The default column value on a fresh schema is ``'new'`` so all
    pre-existing rows remain publishable after the migration; the new
    constraint is enforced for any row the pipeline explicitly tags as
    suppressed (see ``insert_extracted_code(publish_state=...)`` and the
    cold-start gate in ``main.py``).
    """
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT ec.*, rp.url as post_url
        FROM extracted_codes ec
        JOIN raw_posts rp ON rp.id = ec.post_id
        WHERE ec.published = 0
          AND (ec.expiry_parsed IS NULL OR ec.expiry_parsed > datetime('now'))
          AND (ec.publish_state IS NULL OR ec.publish_state = 'new')
          AND NOT EXISTS (
              SELECT 1 FROM extracted_codes higher
              WHERE higher.code = ec.code
                AND CASE UPPER(higher.server)
                      WHEN 'JP' THEN 3
                      WHEN 'GL' THEN 2
                      WHEN 'EN' THEN 2
                      WHEN 'TW' THEN 1
                      ELSE 0
                    END > CASE UPPER(ec.server)
                      WHEN 'JP' THEN 3
                      WHEN 'GL' THEN 2
                      WHEN 'EN' THEN 2
                      WHEN 'TW' THEN 1
                      ELSE 0
                    END
          )
        ORDER BY
          CASE UPPER(ec.server)
            WHEN 'JP' THEN 3
            WHEN 'GL' THEN 2
            WHEN 'EN' THEN 2
            WHEN 'TW' THEN 1
            ELSE 0
          END DESC,
          ec.extracted_at ASC
        """,
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_codes_needing_publish(limit: int = 0) -> list:
    """
    Alias for get_unpublished_codes(). Returns extracted codes that have not
    yet been published (published=0 and not expired).

    When limit > 0, caps the result to at most `limit` rows.
    Used by the pipeline resume path (spec §11 P4) to recover codes that were
    extracted but whose publisher step was interrupted.

    t_2b0f061a: also excludes rows where ``publish_state != 'new'`` (the
    same exclusion as ``get_unpublished_codes``). The resume Layer 3 path
    in ``_recover_incomplete_posts`` is therefore guaranteed to skip
    baseline-suppressed rows even if a previous cycle crashed mid-publish
    and left them with ``published=0``.
    """
    conn = get_connection()
    query = """
        SELECT ec.*, rp.url as post_url
        FROM extracted_codes ec
        JOIN raw_posts rp ON rp.id = ec.post_id
        WHERE ec.published = 0
          AND (ec.expiry_parsed IS NULL OR ec.expiry_parsed > datetime('now'))
          AND (ec.publish_state IS NULL OR ec.publish_state = 'new')
          AND NOT EXISTS (
              SELECT 1 FROM extracted_codes higher
              WHERE higher.code = ec.code
                AND CASE UPPER(higher.server)
                      WHEN 'JP' THEN 3
                      WHEN 'GL' THEN 2
                      WHEN 'EN' THEN 2
                      WHEN 'TW' THEN 1
                      ELSE 0
                    END > CASE UPPER(ec.server)
                      WHEN 'JP' THEN 3
                      WHEN 'GL' THEN 2
                      WHEN 'EN' THEN 2
                      WHEN 'TW' THEN 1
                      ELSE 0
                    END
          )
        ORDER BY
          CASE UPPER(ec.server)
            WHEN 'JP' THEN 3
            WHEN 'GL' THEN 2
            WHEN 'EN' THEN 2
            WHEN 'TW' THEN 1
            ELSE 0
          END DESC,
          ec.extracted_at ASC
    """
    if limit > 0:
        query += f" LIMIT {limit}"
    rows = conn.execute(query).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_cold_start_health_sample(limit: int = 0) -> list:
    """
    Sample rows from ``extracted_codes`` for the cold-start health check post.

    t_bcb75587: this is the dedicated feed for the cold-start
    ``[Health Check OK]`` post. It is intentionally NOT the publish
    queue — see the contract below for the differences.

    t_7c3c24b1 B2 (cold-start health check 範例標示, queue safety
    half) and t_4a3ba0e4 docstring fix: the sample must NOT pick
    a row that the publish queue would still surface as a fresh,
    publishable code. A row with ``published=0`` AND
    ``publish_state='new'`` (the default value) is by definition
    "still in the publish queue" — using such a row as the
    health-check sample would put a real publishable code into
    the post text alongside the ``[Health Check OK]`` marker,
    and a downstream consumer scanning for the marker would
    silently consume a code that the bot intended to publish.
    To keep the two paths independent, the WHERE clause selects
    ONLY rows the publish queue has already released
    (``published != 0`` or ``publish_state != 'new'``) —
    publishable rows (``published=0`` AND
    ``publish_state='new'``) are **never** returned as a
    health-check sample, regardless of whether the preferred
    set is empty. When no preferred row exists (a brand-new
    DB, or one whose only rows are still publishable), this
    function returns ``[]`` and the caller
    (:func:`_find_real_cold_start_health_entry`) yields ``None``
    so :func:`_format_cold_start_health_status_post` takes over
    — the publishable row is left in the publish queue
    untouched and will go through the normal Step 7 path next
    cycle.

    Contract (per t_bcb75587 acceptance criteria + t_7c3c24b1
    safety update, t_4a3ba0e4 docstring contract clarification):

      * Reads ``extracted_codes`` directly, joined with ``raw_posts`` to
        surface ``post_url`` (so the formatter can render a
        ``🔗 Source: ...`` line the same way it does for a real
        publish). No other table is consulted.

      * **Eligible rows**: only those the publish queue has already
        released or that were explicitly tagged as
        non-publishable. Concretely, the WHERE clause restricts
        to ``published != 0`` OR ``publish_state != 'new'``. This
        keeps the health check sample disjoint from the
        publish queue — a code shown in the health check post
        cannot also slip into a normal Step 7 post.

      * **No publishable fallback**: publishable rows
        (``published=0`` AND ``publish_state='new'``) are
        permanently excluded from the sample. When no eligible
        row is found (a brand-new DB with no rows yet, a DB
        whose only rows are still publishable, or only expired
        rows remain), this function returns ``[]``. The
        status path (:func:`_format_cold_start_health_status_post`)
        is the single escape hatch for the cold-start post:
        the caller in
        :func:`_find_real_cold_start_health_entry` still applies
        ``_is_likely_redeem_code`` and defers to the status
        path when the sample list is empty. There is **no**
        "return publishable rows anyway" or "fall back to
        publishable rows when nothing else exists" branch —
        do not reintroduce one in future edits.

      * Expiry filter is still applied
        (``expiry_parsed IS NULL OR expiry_parsed > datetime('now')``)
        so the sample looks live — the formatter would otherwise
        format a clearly-stale "Code: X" line.

      * **No cross-server dedup** (``NOT EXISTS`` filter from
        ``get_codes_needing_publish`` is omitted). The publish
        queue dedups so each unique code appears at most once
        per server priority ladder. The health check sample
        just needs *any* real row to render; two rows for the
        same code on different servers are both real and both
        usable as a sample.

      * Ordering is stable: server priority DESC, then
        ``extracted_at`` ASC, then ``id`` ASC. The ``id`` tiebreaker
        is the dedup key for rows that share a server and an
        ``extracted_at`` second (which happens in batch inserts).

    The health check is purely a system-test / example post;
    it does not consume the publish queue, does not mark any
    row as published, and never causes a normal code drop to
    be silently redirected into the operator feed.

    Args:
        limit: when > 0, caps the result to at most ``limit`` rows.
            The caller (``_find_real_cold_start_health_entry``) only
            needs the first row that passes
            ``_is_likely_redeem_code``, so a small limit is enough;
            the default (0 = unlimited) preserves the same shape
            as ``get_codes_needing_publish`` for test symmetry.

    Returns:
        list[dict] of ``extracted_codes`` columns plus ``post_url``
        from ``raw_posts``. Empty list when the table is empty or
        every row is expired.

    See also:
        ``get_codes_needing_publish`` — the publish queue, which
        DOES filter on ``publish_state='new'`` and ``published=0``
        and applies the cross-server dedup. The two helpers are
        intentionally separate; the health check must never
        accidentally consume the publish queue, and the publish
        queue must never accidentally surface a suppressed row.
    """
    conn = get_connection()
    # t_7c3c24b1 B2: the sample must NOT pick a row that the
    # publish queue would still surface as a fresh, publishable
    # code. A row with ``published=0`` AND
    # ``publish_state='new'`` (the default) is by definition
    # "still in the publish queue" — using such a row as the
    # health-check sample would put a real publishable code
    # into the post text alongside the ``[Health Check OK]``
    # marker. Per the W2 contract, the sample's WHERE clause
    # excludes publishable rows entirely. When the preferred
    # set is empty (a brand-new DB, or one with only
    # publishable rows), the function returns ``[]`` so the
    # status path takes over — the publishable row stays in
    # the publish queue and will go through the normal
    # Step 7 path next cycle.
    preferred_query = """
        SELECT ec.*, rp.url as post_url
        FROM extracted_codes ec
        JOIN raw_posts rp ON rp.id = ec.post_id
        WHERE (ec.expiry_parsed IS NULL
               OR ec.expiry_parsed > datetime('now'))
          AND (ec.published != 0
               OR (ec.publish_state IS NOT NULL
                   AND ec.publish_state != 'new'))
        ORDER BY
          CASE UPPER(ec.server)
            WHEN 'JP' THEN 3
            WHEN 'GL' THEN 2
            WHEN 'EN' THEN 2
            WHEN 'TW' THEN 1
            ELSE 0
          END DESC,
          ec.extracted_at ASC,
          ec.id ASC
    """
    rows = conn.execute(preferred_query).fetchall()
    if limit > 0:
        rows = rows[:limit]
    conn.close()
    return [dict(r) for r in rows]


def count_baseline_suppressed_codes() -> int:
    """Return how many ``extracted_codes`` rows are currently suppressed.

    t_2b0f061a: observability helper for the cold-start baseline
    suppression gate. Used by ``_log_publishable_queue_breakdown`` so
    operators can see at a glance when a cycle is dominated by baseline
    rows (which is the expected steady state for the first cycle after
    a fresh DB / checkpoint wipe, but is otherwise a sign of regression).
    Returns 0 when the table is empty or the column is missing.
    """
    conn = get_connection()
    try:
        # Defensive: the column may be missing on a DB that has not yet
        # run the migration. PRAGMA table_info lets us skip the count
        # without raising.
        cols = {row[1] for row in conn.execute("PRAGMA table_info(extracted_codes)").fetchall()}
        if "publish_state" not in cols:
            return 0
        (count,) = conn.execute(
            """
            SELECT COUNT(*) FROM extracted_codes
            WHERE publish_state IS NOT NULL
              AND publish_state != 'new'
              AND published = 0
            """
        ).fetchone()
    finally:
        conn.close()
    return int(count or 0)


def mark_expired_codes():
    """Mark codes where expiry_parsed has passed (soft-delete from publishing)."""
    conn = get_connection()
    conn.execute(
        """
        UPDATE extracted_codes
        SET published = -1
        WHERE expiry_parsed IS NOT NULL
          AND expiry_parsed < datetime('now')
          AND published = 0
        """,
    )
    conn.commit()
    conn.close()


def get_published_codes_count_since(since_minutes: int = 60) -> int:
    """Count codes published in the last N minutes (for rate-limit checks)."""
    conn = get_connection()
    (count,) = conn.execute(
        """
        SELECT COUNT(*) FROM extracted_codes
        WHERE published = 1
          AND published_at > datetime('now', ?)
        """,
        (f"-{since_minutes} minutes",),
    ).fetchone()
    conn.close()
    return count


# ── publish_attempts ──────────────────────────────────────────────────────────

def record_publish_attempt(
    code_id: int,
    dry_run: bool,
    request_text: str,
    status: str,
    http_status: int | None = None,
    provider_post_id: str | None = None,
    response_excerpt: str | None = None,
) -> int:
    """
    Record a publish attempt (success or failure).

    Returns the row id of the inserted record.
    """
    conn = get_connection()
    cursor = conn.execute(
        """
        INSERT INTO publish_attempts
            (code_id, dry_run, request_text, status, http_status,
             provider_post_id, response_excerpt)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (code_id, int(dry_run), request_text, status, http_status,
         provider_post_id, response_excerpt),
    )
    conn.commit()
    row_id: int | None = cursor.lastrowid
    assert row_id is not None, "cursor.lastrowid should not be None after successful INSERT"
    conn.close()
    return row_id


def count_publish_attempts_for_code(code_id: int) -> int:
    """
    Return the number of ``publish_attempts`` rows for a given ``code_id``.

    Per t_a85e74af W1: this counter is used by the cold-start
    health check ONLY as the "did the publisher insert a new row
    on this call" guard. The caller snapshots the count before
    invoking the publisher and re-reads it after; ``after >
    before`` proves a new row was inserted for this call. It is
    NOT the unified success signal — the live publisher also
    writes rows for failures (status='atproto_error' /
    'rate_limited' / 'network_error' / unexpected response),
    each with an empty provider_post_id, so a delta > 0 by
    itself cannot tell success from failure. The real success
    check still lives in
    ``latest_publish_attempt_for_code``'s status /
    provider_post_id validation, applied to the new row.

    This is a thin COUNT(*) wrapper, but isolating it here keeps
    the SQL out of main.py and lets tests patch it if they need
    to simulate "publisher ran but wrote nothing" (the failure
    branch of the cold-start health check).
    """
    conn = get_connection()
    (count,) = conn.execute(
        "SELECT COUNT(*) FROM publish_attempts WHERE code_id = ?",
        (code_id,),
    ).fetchone()
    conn.close()
    return int(count or 0)


def latest_publish_attempt_for_code(code_id: int) -> dict | None:
    """
    Return the most recent ``publish_attempts`` row for a given ``code_id``.

    Per t_c1b02796 B1: the cold-start health check can no longer
    rely on a row-count delta alone — the live publisher records
    rows for failures too (``status='atproto_error'`` /
    ``'rate_limited'`` / ``'network_error'`` / ``'atproto_error'`` on
    unexpected response) with no ``provider_post_id``. Treating
    "any new row" as success would silently mark a failed live post
    as ``[Health Check OK]``, which is the exact bug the B1 audit
    flagged.

    This helper returns the most recent row (or ``None`` if the code
    has never been attempted) so the caller can inspect
    ``status`` / ``dry_run`` / ``provider_post_id`` and decide
    whether the attempt was a real success:

      - dry-run:     ``status == 'dry_run'`` ⇒ OK
      - live:        ``status == 'success'`` AND non-empty
                      ``provider_post_id`` ⇒ OK
      - any other status (atproto_error / rate_limited / network_error
        / unexpected response): the live publisher reached the
        network or the AT Protocol client and recorded the failure;
        the cold-start health check must NOT flip its persisted
        flag in this case.

    Ordering by ``id DESC`` matches the publisher's write order
    (the publisher appends one row per attempt; SQLite AUTOINCREMENT
    is monotonic per row insertion, so the highest id is the most
    recent attempt for that code_id).
    """
    conn = get_connection()
    row = conn.execute(
        "SELECT * FROM publish_attempts WHERE code_id = ? "
        "ORDER BY id DESC LIMIT 1",
        (code_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row is not None else None


# ── pipeline_checkpoints ────────────────────────────────────────────────────────

def get_checkpoint(source: str, account: str, server: str) -> dict | None:
    """Return checkpoint row or None."""
    conn = get_connection()
    row = conn.execute(
        """SELECT * FROM pipeline_checkpoints
           WHERE source=? AND account=? AND server=?""",
        (source, account, server),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def upsert_checkpoint(
    source: str,
    account: str,
    server: str,
    cursor_type: str,
    cursor_value: Optional[str] = None,
    cursor_json: Optional[str] = None,
    last_seen_post_id: Optional[str] = None,
    last_seen_created_at: Optional[str] = None,
    last_seen_text_snippet: Optional[str] = None,
):
    """Insert or update a pipeline checkpoint."""
    conn = get_connection()
    conn.execute(
        """
        INSERT OR REPLACE INTO pipeline_checkpoints
            (source, account, server, cursor_type, cursor_value, cursor_json,
             last_seen_post_id, last_seen_created_at, last_seen_text_snippet, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """,
        (source, account, server, cursor_type, cursor_value, cursor_json,
         last_seen_post_id, last_seen_created_at, last_seen_text_snippet),
    )
    conn.commit()
    conn.close()


# ── pipeline_runs ─────────────────────────────────────────────────────────────

def start_pipeline_run() -> int:
    """Start a pipeline run, return its integer id."""
    conn = get_connection()
    cursor = conn.execute(
        "INSERT INTO pipeline_runs (status) VALUES ('running')"
    )
    run_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return run_id


def finish_pipeline_run(
    run_id: int,
    status: str,
    metrics: dict,
    error: Optional[str] = None,
    source_unavailable: Optional[str] = None,
):
    """Mark a pipeline run as finished with final status and metrics."""
    conn = get_connection()
    conn.execute(
        """
        UPDATE pipeline_runs SET
            finished_at = CURRENT_TIMESTAMP,
            status = ?,
            posts_collected = ?,
            posts_new = ?,
            posts_coarse_passed = ?,
            llm_batches = ?,
            codes_inserted = ?,
            published_count = ?,
            error = ?,
            source_unavailable = ?
        WHERE id = ?
        """,
        (
            status,
            metrics.get("posts_collected", 0),
            metrics.get("posts_new", 0),
            metrics.get("posts_coarse_passed", 0),
            metrics.get("llm_batches", 0),
            metrics.get("codes_inserted", 0),
            metrics.get("published_count", 0),
            error,
            source_unavailable,
            run_id,
        ),
    )
    conn.commit()
    conn.close()


# ── raw_posts ──────────────────────────────────────────────────────────────────

def upsert_raw_post(
    post_id: str,
    server: str,
    account: str,
    platform: str,
    text: str,
    created_at: str,
    is_retweet: bool = False,
    has_image: bool = False,
    url: Optional[str] = None,
    raw_json: Optional[str] = None,
) -> dict:
    """Insert a raw post; return {'inserted': bool, 'duplicate': bool}.

    Defense-in-depth guard: refuses to insert a post whose ``url`` matches
    the legacy Bahamut ``&last=1`` tail-page pattern. The current
    BahamutCollector (SeSe first-floor only, commit 3495908) never produces
    such URLs, but the guard exists so that any future refactor that
    re-introduces the extra fetch fails closed at the storage layer
    instead of silently repopulating the publishable queue with ghost
    rows (e.g. "週一補給福利", "ValorAct", "NothingEverlasting" — see
    scripts/cleanup_bahamut_last1_ghost_data.sql for the cleanup
    that removed the legacy data on 2026-06-01).

    Rejection is silent (``inserted=False, duplicate=False, rejected=True``)
    and never raises — the legacy collector was not raising either, and
    a raise here would crash the pipeline if a future developer wrote
    code that exercised the new code path against a stale fixture.
    """
    rejected = False
    if is_bahamut_last1_url(url):
        # Logged at WARNING so a regression in a future refactor surfaces
        # in the operator's logs but does not crash the pipeline.
        logger.warning(
            "Refusing to insert raw_post id=%s: url contains legacy "
            "Bahamut &last=1 tail-page param. The current collector "
            "must not produce such URLs; this guard is the storage "
            "layer's defense-in-depth against the legacy "
            "_get_thread_posts(..., fetch_last_page=True) extra "
            "fetch (see scripts/cleanup_bahamut_last1_ghost_data.sql).",
            post_id,
        )
        return {"inserted": False, "duplicate": False, "rejected": True}

    conn = get_connection()
    try:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO raw_posts
                (id, server, account, platform, text, created_at,
                 is_retweet, has_image, url, raw_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (post_id, server, account, platform, text, created_at,
             int(is_retweet), int(has_image), url, raw_json),
        )
        conn.commit()
        inserted = cur.rowcount > 0
    finally:
        conn.close()
    return {"inserted": inserted, "duplicate": not inserted, "rejected": False}


# ── LLM extraction attempts ────────────────────────────────────────────────────

def upsert_llm_extraction_attempt(
    post_id: str,
    batch_index: int,
    prompt_excerpt: Optional[str] = None,
    response_json: Optional[str] = None,
    success: bool = False,
    error_message: Optional[str] = None,
    tokens_used: Optional[int] = None,
):
    """Record an LLM extraction attempt."""
    conn = get_connection()
    conn.execute(
        """
        INSERT INTO llm_extraction_attempts
            (post_id, batch_index, prompt_excerpt, response_json,
             success, error_message, tokens_used)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (post_id, batch_index, prompt_excerpt, response_json,
         int(success), error_message, tokens_used),
    )
    conn.commit()
    conn.close()


# t_2fc51d55: parser-handled completion marker. Wikiru / Fandom
# coarse-passed posts are extracted by their deterministic parser
# without going through the LLM. ``get_coarse_passed_unprocessed()``
# only consults ``llm_extraction_attempts`` to decide if a post still
# needs work, so without a marker row the same post is returned by
# resume Layer 2 on every cycle (re-running the parser, attempting
# duplicate inserts; for Fandom expired-only posts, parser returns
# rows but ``include_expired=False`` strips them → 0 extractions,
# no ``extracted_codes`` row → infinite resume loop). To break the
# loop, we record a marker row in the same table the
# ``get_coarse_passed_unprocessed()`` consults. The marker is named
# explicitly so the contract is unambiguous:
#
#   * ``prompt_excerpt`` = ``"parser:<platform>"`` — distinguishes a
#     deterministic-parser success from an LLM success. LLM attempts
#     set ``prompt_excerpt`` to a non-empty user-prompt excerpt
#     (first 500 chars), so a literal ``"parser:wikiru"`` / ``"parser:fandom"``
#     prefix is a strong signal that no LLM was called.
#   * ``response_json`` = ``None`` — the parser does not produce a
#     JSON response; the field stays NULL to make this obvious in
#     queries.
#   * ``error_message`` = ``None`` — the parser succeeded, no error.
#   * ``success`` = ``True`` — this is the gate that makes
#     ``get_coarse_passed_unprocessed()`` skip the post from now on.
#
# Callers (main.py fresh Step 5 + resume Layer 2) invoke this helper
# after the parser produces at least one row, regardless of whether
# any of those rows survive downstream filtering (e.g. Fandom
# ``include_expired=False`` strips expired rows). The post has been
# deterministically handled either way; re-running the parser would
# produce the same rows and try to insert the same codes.
#
# Audit contract (t_2fc51d55 B1):
#   * Resume Wikiru parser-handled → ``get_coarse_passed_unprocessed()``
#     skips the post.
#   * Resume Fandom active+expired parser-handled → same.
#   * Resume Fandom expired-only parser-handled → no ``extracted_codes``
#     row, never enters ``get_unpublished_codes()`` /
#     ``get_codes_needing_publish()``, and skipped by
#     ``get_coarse_passed_unprocessed()``.
#   * Fresh Step 5 parser-handled Wikiru / Fandom → next cycle's
#     resume query skips them.
#   * Parser 0 row → LLM fallback path is unchanged (LLMFineFilter
#     writes its own ``llm_extraction_attempts`` row).
def mark_parser_handled(
    post_id: str,
    parser_label: str,
    *,
    batch_index: int = 0,
) -> None:
    """Record a parser-handled completion marker for a coarse-passed post.

    See module docstring above for the contract. ``parser_label`` is
    the platform identifier (e.g. ``"wikiru"``, ``"fandom"``).
    """
    if not post_id:
        # Defensive: never crash the cycle on a missing post_id.
        return
    conn = get_connection()
    conn.execute(
        """
        INSERT INTO llm_extraction_attempts
            (post_id, batch_index, prompt_excerpt, response_json,
             success, error_message, tokens_used)
        VALUES (?, ?, ?, NULL, 1, NULL, NULL)
        """,
        (post_id, batch_index, f"parser:{parser_label}"),
    )
    conn.commit()
    conn.close()


def get_unprocessed_raw_posts(limit: int) -> list[dict]:
    """Return raw_posts that have no coarse_filter_results entry (unprocessed)."""
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT rp.* FROM raw_posts rp
        LEFT JOIN coarse_filter_results cfr ON rp.id = cfr.post_id
        WHERE cfr.post_id IS NULL
        ORDER BY rp.fetched_at ASC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_coarse_passed_unprocessed(
    limit: int,
    retry_window_seconds: int | None = None,
) -> list[dict]:
    """Return coarse-passed posts that still need LLM processing.

    P1-A: cross-cycle resume. Posts are returned when ANY of:
      - they have never been sent to the LLM (``le.post_id IS NULL``), OR
      - the LLM never produced a successful attempt for them, AND the most
        recent attempt is older than the retry window (so we don't burn the
        endpoint inside a 60s cooldown — audit F1: "retry 間隔必須大於 60 秒").

    Posts whose latest attempt is a recent failure (within the window) are
    skipped; they become eligible again once the window elapses. Posts with
    at least one successful attempt are never re-queued — the
    ``extracted_codes`` code+server unique index is the dedup gatekeeper.
    """
    if retry_window_seconds is None:
        retry_window_seconds = int(getattr(config, "LLM_RETRY_MIN_INTERVAL_SECONDS", 60))
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT rp.* FROM raw_posts rp
        JOIN coarse_filter_results cfr ON rp.id = cfr.post_id
        WHERE cfr.passed = 1
          AND (
            -- Never attempted.
            NOT EXISTS (
              SELECT 1 FROM llm_extraction_attempts le
              WHERE le.post_id = rp.id
            )
            OR
            -- Attempted but no success yet AND the most-recent attempt
            -- is older than the retry window (so we can safely retry).
            (
              NOT EXISTS (
                SELECT 1 FROM llm_extraction_attempts le
                WHERE le.post_id = rp.id AND le.success = 1
              )
              AND datetime((
                SELECT attempted_at FROM llm_extraction_attempts
                WHERE post_id = rp.id
                ORDER BY id DESC
                LIMIT 1
              )) < datetime('now', ?)
            )
          )
        ORDER BY rp.fetched_at ASC
        LIMIT ?
        """,
        (f"-{retry_window_seconds} seconds", limit),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── cleanup ───────────────────────────────────────────────────────────────────

def cleanup_raw_data(now: datetime = None) -> dict:
    """Delete expired raw_json and old LLM attempt payloads. Returns stats."""
    if now is None:
        now = datetime.now(timezone.utc)
    # SQLite datetime() doesn't understand timezone-aware ISO strings;
    # strip tzinfo and compute cutoff in Python to avoid SQLite string concat
    # issues with full ISO timestamps.
    now_naive = now.replace(tzinfo=None)
    raw_cutoff = now_naive - timedelta(days=config.RAW_JSON_RETENTION_DAYS)
    llm_cutoff = now_naive - timedelta(days=config.LLM_ATTEMPT_RETENTION_DAYS)

    conn = get_connection()
    cur = conn.cursor()

    # Clear raw_json older than cutoff
    cur.execute(
        """UPDATE raw_posts
           SET raw_json = NULL
           WHERE raw_json IS NOT NULL
             AND fetched_at < datetime(?)""",
        (raw_cutoff.isoformat(),),
    )
    raw_cleared = cur.rowcount

    # Enforce max rows cap on retained raw_json payloads (keep newest N)
    cur.execute(
        "SELECT COUNT(*) FROM raw_posts WHERE raw_json IS NOT NULL"
    )
    total_with_payload = cur.fetchone()[0]
    if total_with_payload > config.RAW_JSON_RETENTION_MAX_ROWS:
        excess = total_with_payload - config.RAW_JSON_RETENTION_MAX_ROWS
        # Keep newest N, NULL the older ones (by fetched_at ASC = oldest first)
        cur.execute(
            """UPDATE raw_posts SET raw_json = NULL
               WHERE raw_json IS NOT NULL AND id IN (
                   SELECT id FROM raw_posts
                   WHERE raw_json IS NOT NULL
                   ORDER BY fetched_at ASC, id ASC
                   LIMIT ?
               )""",
            (excess,),
        )
        raw_cleared += cur.rowcount

    # Clear payload fields of old LLM extraction attempts (keep row as stage marker
    # so get_coarse_passed_unprocessed() still sees the post was already attempted).
    # We keep post_id, success, tokens_used, attempted_at; null out the large payloads.
    cur.execute(
        """UPDATE llm_extraction_attempts
           SET prompt_excerpt = NULL,
               response_json = NULL,
               error_message = NULL,
               batch_index = -1
           WHERE attempted_at < datetime(?)
             AND (prompt_excerpt IS NOT NULL
                  OR response_json IS NOT NULL
                  OR error_message IS NOT NULL)""",
        (llm_cutoff.isoformat(),),
    )
    llm_cleared = cur.rowcount

    conn.commit()
    conn.close()
    return {"raw_json_cleared": raw_cleared, "llm_attempts_cleared": llm_cleared}
