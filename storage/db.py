"""
R1999 Code Bot v2 — SQLite storage layer.

Handles initialisation, migration, upserts, dedup and expiry queries.
All write operations are idempotent (INSERT OR IGNORE / ON CONFLICT).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from datetime import UTC, datetime, timedelta

import config

logger = logging.getLogger(__name__)


def _now() -> datetime:
    """Return current UTC datetime. Replace with a frozen mock in tests."""
    return datetime.now(UTC)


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
    with open(schema_path, encoding="utf-8") as f:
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

    # ── t_a212d9d6 Fix #3 + Fix #4: idempotent migrations for the
    # NOCASE unique index and the new ``extracted_code_provenance``
    # table. Fresh DBs already have them (schema.sql runs CREATE TABLE
    # / CREATE UNIQUE INDEX IF NOT EXISTS); legacy DBs need explicit
    # index rebuild + table creation.
    #
    # ORDER MATTERS: the ``extracted_code_provenance`` table MUST exist
    # before the legacy NOCASE migration runs, because the migration
    # records loser rows as provenance inserts (round-3 fix for
    # t_b9320ff3). The pre-fix ordering was opposite — table creation
    # followed the index rebuild — which is fine for fresh DBs (no
    # collisions → no provenance writes) but breaks atomicity for legacy
    # DBs (the migration would fail with "no such table" if it tried to
    # insert provenance rows).
    _ensure_table(
        conn,
        table="extracted_code_provenance",
        ddl="""
        CREATE TABLE IF NOT EXISTS extracted_code_provenance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code_id INTEGER NOT NULL REFERENCES extracted_codes(id),
            source_authority TEXT NOT NULL,
            post_id TEXT NOT NULL,
            post_url TEXT,
            observed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(code_id, post_id)
        )
        """,
    )
    _ensure_index(
        conn,
        table="extracted_code_provenance",
        index_name="idx_provenance_code_id",
        columns=("code_id",),
    )
    _ensure_index(
        conn,
        table="extracted_code_provenance",
        index_name="idx_provenance_authority",
        columns=("source_authority",),
    )

    # Generic direct-LLM completion is durable only after extraction
    # persistence. Existing databases are backfilled exactly once from
    # successful legacy attempts; later attempts are never auto-promoted.
    _ensure_table(
        conn,
        table="llm_post_completions",
        ddl="""
        CREATE TABLE IF NOT EXISTS llm_post_completions (
            post_id TEXT PRIMARY KEY REFERENCES raw_posts(id),
            completed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """,
    )
    _ensure_index(
        conn,
        table="llm_post_completions",
        index_name="idx_llm_completions_completed_at",
        columns=("completed_at",),
    )
    backfill_marker = "llm_post_completions_backfill_v1"
    marker_row = conn.execute(
        "SELECT value FROM app_settings WHERE key = ?", (backfill_marker,)
    ).fetchone()
    if marker_row is None:
        conn.execute(
            """INSERT OR IGNORE INTO llm_post_completions(post_id)
               SELECT DISTINCT post_id FROM llm_extraction_attempts WHERE success = 1"""
        )
        conn.execute(
            """INSERT INTO app_settings(key, value) VALUES (?, 'done')
               ON CONFLICT(key) DO NOTHING""",
            (backfill_marker,),
        )
        conn.commit()

    # ── t_b9320ff3 round-3: atomic legacy NOCASE migration ─────────────
    # Wrap the collision reconciliation + index rebuild in a single
    # transaction so a partial state is impossible. If the legacy
    # index rebuild fails (e.g. due to an unexpected schema state) the
    # whole transaction rolls back and ``init_db()`` re-raises so the
    # operator can inspect the cause.
    try:
        conn.execute("BEGIN IMMEDIATE")
        migration_stats = _ensure_unique_index_nocase(
            conn,
            table="extracted_codes",
            index_name="idx_code_server",
            columns=("code", "server"),
        )
        if migration_stats.get("collisions_found"):
            logger.info(
                "Legacy NOCASE migration reconciled %d collision group(s); "
                "%d loser row(s) deleted, %d provenance row(s) recorded, "
                "%d winner row(s) merged.",
                migration_stats["collisions_found"],
                migration_stats["loser_rows_deleted"],
                migration_stats["loser_provenance_recorded"],
                migration_stats["winners_merged"],
            )
        conn.execute("COMMIT")
    except Exception:
        # Roll back to the pre-migration state so a failed upgrade
        # never leaves the DB half-migrated. Re-raise so init_db()
        # propagates the real error to the caller.
        try:
            conn.execute("ROLLBACK")
        except sqlite3.OperationalError:  # pragma: no cover
            pass
        raise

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


def _ensure_table(conn: sqlite3.Connection, table: str, ddl: str) -> None:
    """Idempotently create ``table`` if it does not exist.

    SQLite has no ``CREATE TABLE IF NOT EXISTS`` failure mode we care
    about — the DDL already contains ``IF NOT EXISTS`` — so we just
    execute it. Belt-and-suspenders: wrap in try/except so a partial
    init / pre-existing state never raises.
    """
    try:
        conn.execute(ddl)
    except sqlite3.OperationalError as exc:  # pragma: no cover — race / leftover
        if "already exists" not in str(exc).lower():
            raise


def _ensure_index(
    conn: sqlite3.Connection,
    *,
    table: str,
    index_name: str,
    columns: tuple[str, ...],
) -> None:
    """Idempotently create a non-unique index on ``table``.

    SQLite has no ``CREATE INDEX IF NOT EXISTS`` failure mode we care
    about — the DDL already contains ``IF NOT EXISTS`` — so we just
    execute it.
    """
    cols = ", ".join(columns)
    ddl = f"CREATE INDEX IF NOT EXISTS {index_name} ON {table}({cols})"
    try:
        conn.execute(ddl)
    except sqlite3.OperationalError as exc:  # pragma: no cover — race / leftover
        if "already exists" not in str(exc).lower():
            raise


# ── t_b9320ff3 round-3: legacy NOCASE migration collision reconciliation ────
# Pre-fix (t_a212d9d6) the migration path was:
#   DROP INDEX idx_code_server;  (legacy BINARY)
#   CREATE UNIQUE INDEX idx_code_server ON extracted_codes(code COLLATE NOCASE, server COLLATE NOCASE);
# This blows up with ``IntegrityError: UNIQUE constraint failed`` whenever a
# legacy DB legitimately contains case variants such as ``UP9VYKDG/TW`` and
# ``up9vykdg/tw``. The migration must NOT leave a half-built DB and must NOT
# silently drop rows; it must reconcile each collision into a single
# deterministic canonical row and record the loser as durable provenance so
# no observation evidence is lost.
#
# Design:
#   1. Inspect the existing index. If it is already COLLATE NOCASE the
#      migration is a no-op (fresh DB or already-migrated DB).
#   2. Before dropping the old BINARY index, find all collision groups in
#      ``extracted_codes`` keyed by ``(LOWER(code), LOWER(server))``.
#      Each group is reconciled into one canonical row + N-1 provenance rows.
#      This must happen WHILE the BINARY index still exists so the legacy
#      insert path keeps working — the merge is UPDATE / DELETE on the
#      existing rows, not fresh INSERTs that the new index would block.
#   3. For each collision group:
#      - Pick the canonical row by trusted raw-post authority (via
#        ``raw_posts.platform``); tiebreaker: lowest ``id``.
#      - Merge the winner's nullable metadata with the loser's: prefer the
#        WINNER's non-empty values for ``reward_description``,
#        ``source_url``, ``expiry_hint``, ``expiry_parsed`` (we only fill
#        blanks; we never overwrite a non-blank winner field with a loser's
#        value — the higher-authority row is the source of truth).
#      - For ``published`` / ``published_at``: union semantics — once any
#        observation was published, the merged row stays published, and
#        ``published_at`` is the earliest non-null value (publish happened
#        first → preserve that timestamp for audit).
#      - For ``publish_state`` / ``publish_suppressed_reason``: prefer the
#        WINNER's values (lower-authority suppression must not lift to
#        publishable, higher-authority suppression must not be removed by
#        a loser row).
#   4. Record each loser row's ``(post_id, platform-derived authority)``
#      in ``extracted_code_provenance`` so multi-source evidence is
#      durable. The table's UNIQUE(code_id, post_id) makes this idempotent.
#   5. Delete the loser rows.
#   6. Drop the legacy index and create the NOCASE one. CREATE UNIQUE INDEX
#      succeeds because the collisions have already been removed.
#   7. The whole sequence runs inside a single ``BEGIN ... COMMIT`` (or
#      ``ROLLBACK`` on any exception) so a partial state is impossible.
#
# Idempotency:
#   - Fresh DB: legacy index never existed, no collisions → quick exit.
#   - Already-migrated DB: ``index_exists and has_nocase`` → skip.
#   - Half-migrated DB (legacy index dropped, NOCASE index failed in a prior
#     crash): the ``has_nocase`` check + collision scan still run because
#     the legacy index may already be absent. The collision scan /
#     reconcile still produces the correct canonical set; the final
#     ``CREATE UNIQUE INDEX`` is idempotent on a re-run because collisions
#     are already gone.


def _index_is_already_nocase(
    conn: sqlite3.Connection,
    *,
    table: str,
    index_name: str,
    columns: tuple[str, ...],
) -> bool:
    """Return True when ``index_name`` exists and is already NOCASE on all
    ``columns``. Used by the migration to short-circuit when no rebuild is
    required.
    """
    try:
        cur = conn.execute(f"PRAGMA index_list({table})")
        for row in cur.fetchall():
            # row[1] = name, row[2] = unique flag
            if row[1] != index_name:
                continue
            cols = conn.execute(
                f"PRAGMA index_xinfo({index_name})"
            ).fetchall()
            # cols[i]: (seqno, cid, name, desc, coll, ...)
            nocase_cols = sum(
                1 for c in cols
                if c[1] in columns and (c[4] or "").upper() == "NOCASE"
            )
            return nocase_cols == len(columns)
    except sqlite3.OperationalError:
        pass
    return False


def _find_legacy_case_collisions(
    conn: sqlite3.Connection,
    *,
    table: str,
    columns: tuple[str, ...],
) -> list[list[int]]:
    """Return groups of ``extracted_codes.id`` whose case-folded
    ``(code, server)`` collides with at least one other row.

    Each group has length >= 2. The migration reconciles each group into
    one canonical row.
    """
    if not columns == ("code", "server") or table != "extracted_codes":
        # Defensive: this helper is written for the extracted_codes
        # ``(code, server)`` migration specifically.
        return []
    rows = conn.execute(
        f"""
        SELECT id, code, server
        FROM {table}
        ORDER BY code COLLATE NOCASE, server COLLATE NOCASE, id
        """
    ).fetchall()
    groups: list[list[int]] = []
    current: list[tuple[int, str, str]] = []
    for r in rows:
        rid, code, server = r[0], r[1], r[2]
        key = (code.lower(), server.lower())
        if current and (current[-1][1].lower(), current[-1][2].lower()) == key:
            current.append((rid, code, server))
        else:
            if len(current) >= 2:
                groups.append([rid for rid, _, _ in current])
            current = [(rid, code, server)]
    if len(current) >= 2:
        groups.append([rid for rid, _, _ in current])
    return groups


def _authority_rank_for_post(conn: sqlite3.Connection, post_id: str) -> int:
    """Return the closed-ladder rank for ``post_id`` based on its
    ``raw_posts.platform`` value. Missing posts get the worst rank so they
    never win the canonical selection.
    """
    # Local import: ``collectors.source_authority`` is the closed-ladder
    # source of truth (see t_e99d6284). Avoid a hard module-level
    # dependency on the package so storage.db remains usable in tests that
    # stub collectors away.
    try:
        from collectors.source_authority import (
            authority_for_platform,
            rank_for_authority,
        )
    except Exception:  # pragma: no cover — collectors not in sys.path
        return 999
    row = conn.execute(
        "SELECT platform FROM raw_posts WHERE id = ?", (post_id,),
    ).fetchone()
    platform = (row[0] if row else "") or ""
    return rank_for_authority(authority_for_platform(platform))


def _merge_winner_with_loser(
    winner: dict,
    loser: dict,
    *,
    winner_authority_rank: int,
    loser_authority_rank: int,
) -> dict:
    """Return the merged winner row.

    Winner is never overwritten by a loser for non-empty fields. The
    publish_state / publish_suppressed_reason / published / published_at
    fields use union semantics described in the migration design note.
    """
    merged = dict(winner)
    # reward_description / source_url: prefer winner's non-empty value
    # (winner keeps its own fields verbatim; loser fills a blank only).
    for col in ("reward_description", "source_url"):
        w_val = (merged.get(col) or "").strip()
        l_val = (loser.get(col) or "").strip()
        if not w_val and l_val:
            merged[col] = loser[col]
    # expiry pair: treat hint + parsed as ONE coherent observation
    # (t_8c82b997 round-5 Blocker 2). Combining winner expiry_hint
    # with loser expiry_parsed (or vice versa) constructs a
    # cross-source pair that never existed in either source —
    # e.g. official {hint=2026/07/19, parsed=NULL} paired with
    # Bahamut {hint=2027/12/31, parsed=2027-12-31} would yield
    # {hint=2026/07/19, parsed=2027-12-31}, an impossible
    # observation that keeps the code in the publish queue past
    # the real official expiry. Source-safe rule: a field is filled
    # from the loser ONLY when the winner has neither expiry field;
    # if the winner has any expiry data, the loser's expiry is
    # dropped silently (its observation evidence lives in
    # ``extracted_code_provenance.post_id``).
    w_hint = (merged.get("expiry_hint") or "").strip()
    l_hint = (loser.get("expiry_hint") or "").strip()
    w_parsed = winner.get("expiry_parsed")
    l_parsed = loser.get("expiry_parsed")
    winner_has_any_expiry = bool(w_hint) or bool(w_parsed)
    loser_has_any_expiry = bool(l_hint) or bool(l_parsed)
    if winner_has_any_expiry:
        # winner's expiry pair wins verbatim; loser expiry is
        # intentionally discarded (no cross-source merge).
        if not w_hint and l_hint:
            # Edge case: winner has parsed but no hint AND loser has
            # the matching hint. This is still a cross-source merge
            # (parsed comes from winner, hint from loser), so we
            # drop the loser's hint to preserve coherence. The
            # operator who needs the hint can recover it from
            # provenance.
            pass
        if not w_parsed and l_parsed:
            # Same edge case: winner has hint but no parsed, loser
            # has parsed. Drop the loser's parsed.
            pass
    else:
        # winner has no expiry data — fall back to loser's pair as
        # one unit. If loser has any expiry info, take it
        # verbatim (both hint and parsed together, no mixing with
        # any winner data because winner has none).
        if loser_has_any_expiry:
            merged["expiry_hint"] = loser.get("expiry_hint")
            merged["expiry_parsed"] = loser.get("expiry_parsed")
    # published: union (any true → true).
    if bool(winner.get("published")) or bool(loser.get("published")):
        merged["published"] = 1
    # published_at: earliest non-null (preserve the first publish
    # timestamp for audit; never overwrite a winner's existing timestamp
    # with a loser's earlier/later one).
    w_pub_at = winner.get("published_at")
    l_pub_at = loser.get("published_at")
    if w_pub_at and l_pub_at:
        merged["published_at"] = min(w_pub_at, l_pub_at)
    elif l_pub_at and not w_pub_at:
        merged["published_at"] = l_pub_at
    # publish_state / publish_suppressed_reason: prefer the winner's
    # value. A loser's lower-authority suppression must NOT lift the
    # merged row back to 'new', and a loser's 'new' must NOT undo the
    # winner's suppression.
    return merged


def _reconcile_legacy_case_collisions_and_rebuild_index(
    conn: sqlite3.Connection,
    *,
    table: str,
    index_name: str,
    columns: tuple[str, ...],
) -> dict:
    """Reconcile legacy case collisions and rebuild the unique index as
    NOCASE. Returns a small stats dict for the migration log line.

    See the design note above for the full contract. Atomic: all-or-nothing
    via the surrounding transaction.
    """
    stats = {
        "collisions_found": 0,
        "loser_rows_deleted": 0,
        "loser_provenance_recorded": 0,
        "winners_merged": 0,
        "index_rebuilt": False,
    }
    if not _find_legacy_case_collisions(conn, table=table, columns=columns) and \
            _index_is_already_nocase(
                conn, table=table, index_name=index_name, columns=columns,
            ):
        return stats  # Fresh / already-migrated DB: no work.

    # 1. Detect collision groups (must run BEFORE we drop the legacy
    #    index because we need the old BINARY layout intact to safely
    #    DELETE rows in the merge step).
    groups = _find_legacy_case_collisions(
        conn, table=table, columns=columns,
    )
    stats["collisions_found"] = len(groups)

    if groups:
        logger.info(
            "Legacy NOCASE migration: detected %d case-collision group(s); "
            "reconciling each into one canonical row + N-1 provenance rows.",
            len(groups),
        )

    for group_ids in groups:
        # Load full row dicts in id order so the tiebreaker is
        # deterministic: lowest id wins when authorities tie.
        placeholders = ",".join("?" for _ in group_ids)
        rows = conn.execute(
            f"SELECT * FROM {table} WHERE id IN ({placeholders})",
            group_ids,
        ).fetchall()
        rows = [dict(r) for r in rows]
        # Sort: highest authority first, then lowest id. The rank
        # helper reads raw_posts.platform via a DB query — call it once
        # per row.
        def _key(r):
            return (
                _authority_rank_for_post(conn, r["post_id"]),
                r["id"],
            )
        rows.sort(key=_key)
        winner = rows[0]
        losers = rows[1:]
        # Merge each loser into the winner.
        winner_rank = _authority_rank_for_post(conn, winner["post_id"])
        for loser in losers:
            loser_rank = _authority_rank_for_post(conn, loser["post_id"])
            merged = _merge_winner_with_loser(
                winner, loser,
                winner_authority_rank=winner_rank,
                loser_authority_rank=loser_rank,
            )
            winner = merged
            stats["winners_merged"] += 1
        # Apply the merged winner back to the row. Preserve the
        # winner's id (so all provenance references to it stay valid).
        conn.execute(
            """
            UPDATE extracted_codes SET
                reward_description = ?,
                expiry_hint = ?,
                expiry_parsed = ?,
                source_url = ?,
                published = ?,
                published_at = ?
            WHERE id = ?
            """,
            (
                winner.get("reward_description"),
                winner.get("expiry_hint"),
                winner.get("expiry_parsed"),
                winner.get("source_url"),
                int(bool(winner.get("published"))),
                winner.get("published_at"),
                winner["id"],
            ),
        )
        # Record each loser as durable provenance.
        for loser in losers:
            # Translate rank → authority label so the provenance row is
            # human-readable in audit queries.
            try:
                from collectors.source_authority import (
                    authority_for_platform,
                )
            except Exception:  # pragma: no cover
                authority = "bahamut"
            else:
                row = conn.execute(
                    "SELECT platform FROM raw_posts WHERE id = ?",
                    (loser["post_id"],),
                ).fetchone()
                platform = (row[0] if row else "") or ""
                authority = authority_for_platform(platform)
            # Read the loser's source_url from raw_posts (the extracted_codes
            # row's source_url may be NULL for a Bahamut row whose url
            # was originally empty; the raw_posts row carries the actual
            # link).
            post_row = conn.execute(
                "SELECT url FROM raw_posts WHERE id = ?",
                (loser["post_id"],),
            ).fetchone()
            post_url = (post_row[0] if post_row else "") or loser.get("source_url")
            # t_8c82b997 round-5 Blocker 1: deterministic metadata merge
            # for duplicate (winner_code_id, post_id) provenance rows.
            # Pre-fix logic used ``INSERT OR IGNORE`` which silently
            # dropped the loser-side stronger authority / non-empty URL
            # / earlier observed_at. The fix is split into two SQL
            # statements:
            #
            #   1. ``INSERT OR IGNORE`` with ``observed_at`` included so
            #      a fresh row preserves the loser-side observed_at
            #      when present (re-parenting) or CURRENT_TIMESTAMP
            #      (first write).
            #   2. If the row already existed, an UPDATE that merges
            #      stronger authority / non-empty URL / earlier
            #      observed_at — the deterministic merge rules live in
            #      Python so we keep full control over the authority
            #      ladder rank lookup.
            #
            # observed_at is preserved on first write by including it
            # in the column list. We read the loser's observed_at via a
            # SELECT inside the same statement and fall back to
            # CURRENT_TIMESTAMP when no prior row exists.
            try:
                # Compute the loser's authority_rank for the merge.
                try:
                    loser_authority_rank = _authority_rank_for_post(
                        conn, loser["post_id"],
                    )
                except Exception:  # pragma: no cover — defensive
                    loser_authority_rank = 999
                # Step 1: try to insert. observed_at is read from any
                # prior loser-side provenance row (this preserves the
                # original observed_at during re-parenting) or
                # defaulted to CURRENT_TIMESTAMP.
                conn.execute(
                    """
                    INSERT OR IGNORE INTO extracted_code_provenance
                        (code_id, source_authority, post_id, post_url,
                         observed_at)
                    VALUES (?, ?, ?, ?, COALESCE(
                        (SELECT observed_at FROM extracted_code_provenance
                            WHERE code_id = ? AND post_id = ?),
                        CURRENT_TIMESTAMP))
                    """,
                    (
                        int(winner["id"]),
                        str(authority),
                        str(loser["post_id"]),
                        post_url,
                        # observed_at source: try to read it from the
                        # existing loser-side provenance row first
                        # (this preserves history during re-parenting);
                        # COALESCE handles the no-prior-row case.
                        int(loser["id"]),
                        str(loser["post_id"]),
                    ),
                )
                # Step 2: deterministic merge for any pre-existing
                # row. We use Python-side rank lookups so the merge
                # rules are unambiguous: stronger authority wins, the
                # first non-empty URL wins, the earliest observed_at
                # wins. This runs unconditionally because the cost is
                # one SELECT + (rarely) one UPDATE; correctness trumps
                # micro-optimisation here.
                existing_row = conn.execute(
                    "SELECT id, source_authority, post_url, observed_at "
                    "FROM extracted_code_provenance "
                    "WHERE code_id = ? AND post_id = ?",
                    (int(winner["id"]), str(loser["post_id"])),
                ).fetchone()
                if existing_row is not None:
                    existing_authority = existing_row["source_authority"]
                    existing_url = existing_row["post_url"] or ""
                    existing_observed = existing_row["observed_at"]
                    # Merge authority: keep the strongest (lowest
                    # rank). The lookup mirrors
                    # ``collectors.source_authority.rank_for_authority``
                    # so we don't depend on the collectors package.
                    try:
                        from collectors.source_authority import (
                            rank_for_authority as _rank_for_authority,
                        )
                    except Exception:  # pragma: no cover — defensive
                        def _rank_for_authority(a):
                            return (
                                1 if a == "official" else
                                2 if a == "public_wiki" else
                                3 if a == "attributable_guide" else
                                4 if a == "bahamut" else 999
                            )
                    existing_rank = _rank_for_authority(existing_authority)
                    # If equal, keep the existing row's authority
                    # (deterministic no-op); otherwise pick the
                    # stronger one.
                    if loser_authority_rank < existing_rank:
                        merged_authority = str(authority)
                    else:
                        merged_authority = existing_authority
                    # Merge post_url: existing wins on tie, the
                    # loser fills a blank. If both are non-empty and
                    # different, keep the existing (first write wins
                    # to avoid race-condition churn).
                    if existing_url.strip():
                        merged_url = existing_url
                    elif (post_url or "").strip():
                        merged_url = post_url
                    else:
                        merged_url = existing_url
                    # Merge observed_at: keep the earliest
                    # (lexicographic MIN on the ISO-shaped string).
                    # Fetch the loser's observed_at from any
                    # pre-reparenting row pointing at the loser (if
                    # any) so we can compare against the existing
                    # winner-side observed_at.
                    loser_observed_row = conn.execute(
                        "SELECT observed_at FROM extracted_code_provenance "
                        "WHERE code_id = ? AND post_id = ?",
                        (int(loser["id"]), str(loser["post_id"])),
                    ).fetchone()
                    loser_observed = (
                        loser_observed_row["observed_at"]
                        if loser_observed_row else None
                    )
                    if not existing_observed and loser_observed:
                        merged_observed = loser_observed
                    elif existing_observed and not loser_observed:
                        merged_observed = existing_observed
                    elif existing_observed and loser_observed:
                        merged_observed = min(
                            str(existing_observed),
                            str(loser_observed),
                        )
                    else:
                        merged_observed = existing_observed
                    conn.execute(
                        "UPDATE extracted_code_provenance SET "
                        "source_authority = ?, post_url = ?, "
                        "observed_at = ? "
                        "WHERE id = ?",
                        (
                            merged_authority,
                            merged_url,
                            merged_observed,
                            existing_row["id"],
                        ),
                    )
                # Step 3: stats counter. We count every loser
                # provenance row we attempted to record (whether
                # inserted or merged). The actual final provenance
                # row count is the canonical correctness check.
                stats["loser_provenance_recorded"] += 1
            except sqlite3.IntegrityError:
                # UNIQUE(code_id, post_id) already recorded.
                pass
            # t_64e86d72 round-4 Blocker 1: re-parent ALL child rows
            # that reference the loser BEFORE deleting it, otherwise
            # SQLite raises ``IntegrityError: FOREIGN KEY constraint
            # failed`` and the surrounding transaction rolls back —
            # the upgrade is impossible to complete.
            #
            # Two FK children on ``extracted_codes.id``:
            #   1. ``publish_attempts.code_id`` — published/audit
            #      history of THIS specific code_id. A canonical row
            #      must keep the loser-side publish attempts because
            #      they were real publication events for the same
            #      logical code; deleting them is an audit loss.
            #      We UPDATE the FK to point at the winner id.
            #   2. ``extracted_code_provenance.code_id`` — already
            #      created above with INSERT OR IGNORE on the WINNER.
            #      If a legacy schema had pre-existing provenance
            #      rows pointing at the LOSER (e.g. created via a
            #      partial t_a212d9d6 commit before the round-3 fix
            #      landed), we must re-parent them too. Re-parenting
            #      is the lossless option: dropping would silently
            #      delete evidence that the loser was once observed.
            try:
                # 1) publish_attempts re-parenting.
                conn.execute(
                    "UPDATE publish_attempts SET code_id = ? "
                    "WHERE code_id = ?",
                    (int(winner["id"]), int(loser["id"])),
                )
                # 2) extracted_code_provenance re-parenting.
                # t_8c82b997 round-5 Blocker 1 fix: preserve
                # observed_at during re-parenting (the pre-fix
                # SELECT omitted observed_at so SQLite filled
                # CURRENT_TIMESTAMP, silently rewriting history).
                # We project observed_at through the SELECT and use
                # INSERT OR IGNORE so the pre-existing winner-side row
                # (if any) keeps its stronger metadata. The earlier
                # INSERT/UPDATE block above already did the
                # deterministic merge for (winner_code_id,
                # loser.post_id); here we focus on moving the
                # loser-side rows to the winner while preserving their
                # observed_at verbatim.
                conn.execute(
                    """
                    INSERT OR IGNORE INTO extracted_code_provenance
                        (code_id, source_authority, post_id, post_url,
                         observed_at)
                    SELECT ?, source_authority, post_id, post_url,
                           observed_at
                    FROM extracted_code_provenance
                    WHERE code_id = ?
                    """,
                    (int(winner["id"]), int(loser["id"])),
                )
                # After the IGNORE above, any pre-existing winner-side
                # row already had its deterministic merge applied
                # above; the SELECT projection here just moves
                # loser-side rows that did NOT collide. Now apply the
                # deterministic merge for any (winner_code_id,
                # loser_post_id) that already exists but was just
                # touched by this SELECT (the merge runs the same
                # rules as the loser.post_id step above).
                for loser_row in conn.execute(
                    "SELECT post_id, source_authority, post_url, "
                    "observed_at FROM extracted_code_provenance "
                    "WHERE code_id = ?",
                    (int(loser["id"]),),
                ).fetchall():
                    self_post_id = loser_row["post_id"]
                    self_authority = loser_row["source_authority"]
                    self_url = loser_row["post_url"] or ""
                    self_observed = loser_row["observed_at"]
                    existing_row = conn.execute(
                        "SELECT id, source_authority, post_url, "
                        "observed_at FROM extracted_code_provenance "
                        "WHERE code_id = ? AND post_id = ?",
                        (int(winner["id"]), self_post_id),
                    ).fetchone()
                    if existing_row is None:
                        continue
                    # Apply the same deterministic merge.
                    try:
                        from collectors.source_authority import (
                            rank_for_authority as _rank_for_authority,
                        )
                    except Exception:  # pragma: no cover — defensive
                        def _rank_for_authority(a):
                            return (
                                1 if a == "official" else
                                2 if a == "public_wiki" else
                                3 if a == "attributable_guide" else
                                4 if a == "bahamut" else 999
                            )
                    existing_rank = _rank_for_authority(
                        existing_row["source_authority"],
                    )
                    new_rank = _rank_for_authority(self_authority)
                    merged_authority = (
                        self_authority
                        if new_rank < existing_rank
                        else existing_row["source_authority"]
                    )
                    existing_url = existing_row["post_url"] or ""
                    if existing_url.strip():
                        merged_url = existing_url
                    elif self_url.strip():
                        merged_url = self_url
                    else:
                        merged_url = existing_url
                    existing_observed = existing_row["observed_at"]
                    if not existing_observed and self_observed:
                        merged_observed = self_observed
                    elif existing_observed and not self_observed:
                        merged_observed = existing_observed
                    elif existing_observed and self_observed:
                        merged_observed = min(
                            str(existing_observed), str(self_observed),
                        )
                    else:
                        merged_observed = existing_observed
                    conn.execute(
                        "UPDATE extracted_code_provenance SET "
                        "source_authority = ?, post_url = ?, "
                        "observed_at = ? WHERE id = ?",
                        (
                            merged_authority,
                            merged_url,
                            merged_observed,
                            existing_row["id"],
                        ),
                    )
                conn.execute(
                    "DELETE FROM extracted_code_provenance "
                    "WHERE code_id = ?",
                    (int(loser["id"]),),
                )
            except sqlite3.IntegrityError as exc:
                # Surface unexpected FK / UNIQUE failures as a
                # migration error so the surrounding ROLLBACK fires
                # and the operator sees the real cause.
                raise RuntimeError(
                    "lossless NOCASE migration: failed to re-parent "
                    "child rows for loser id="
                    f"{loser['id']} → winner id={winner['id']}: "
                    f"{exc}"
                ) from exc
            # Now safe to delete the loser row — every FK child has
            # been moved to the winner.
            conn.execute(
                "DELETE FROM extracted_codes WHERE id = ?",
                (loser["id"],),
            )
            stats["loser_rows_deleted"] += 1

    # 2. Drop the legacy BINARY index (if present) so the NOCASE one can
    #    be created under the same name. After the collision reconciliation
    #    above the index can no longer reject any insert.
    if _index_exists(conn, table=table, index_name=index_name):
        try:
            conn.execute(f"DROP INDEX {index_name}")
        except sqlite3.OperationalError:  # pragma: no cover
            pass

    # 3. Create the new NOCASE index. CREATE UNIQUE INDEX without
    #    IF NOT EXISTS is intentional here: the helper is the single
    #    owner of this index and the surrounding transaction guarantees
    #    atomicity.
    colls = ", ".join(f"{c} COLLATE NOCASE" for c in columns)
    ddl = f"CREATE UNIQUE INDEX {index_name} ON {table}({colls})"
    conn.execute(ddl)
    stats["index_rebuilt"] = True
    return stats


def _index_exists(
    conn: sqlite3.Connection, *, table: str, index_name: str,
) -> bool:
    """Return True if ``index_name`` exists on ``table``."""
    try:
        cur = conn.execute(f"PRAGMA index_list({table})")
        for row in cur.fetchall():
            if row[1] == index_name:
                return True
    except sqlite3.OperationalError:
        pass
    return False


def _ensure_unique_index_nocase(
    conn: sqlite3.Connection,
    *,
    table: str,
    index_name: str,
    columns: tuple[str, ...],
) -> dict:
    """Idempotently create the COLLATE NOCASE unique index.

    t_a212d9d6 Fix #3 + t_b9320ff3 round-3: a legacy DB created before
    the NOCASE index migration will have a BINARY unique index under
    ``index_name`` AND may legitimately contain case variants such as
    ``UP9VYKDG/TW`` + ``up9vykdg/tw``. The pre-fix migration path
    (DROP + CREATE NOCASE) crashes with ``IntegrityError`` because the
    new index rejects the legacy duplicate rows. The round-3 fix
    reconciles every collision into one deterministic canonical row +
    N-1 durable provenance rows BEFORE rebuilding the index. See
    :func:`_reconcile_legacy_case_collisions_and_rebuild_index` for the
    full design.

    Returns a stats dict suitable for the migration log line:

      ``{"collisions_found": int, "loser_rows_deleted": int, ...}``
    """
    if _index_is_already_nocase(
        conn, table=table, index_name=index_name, columns=columns,
    ):
        return {
            "collisions_found": 0,
            "loser_rows_deleted": 0,
            "loser_provenance_recorded": 0,
            "winners_merged": 0,
            "index_rebuilt": False,
        }
    return _reconcile_legacy_case_collisions_and_rebuild_index(
        conn, table=table, index_name=index_name, columns=columns,
    )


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


def get_raw_posts_by_ids(post_ids: list[str]) -> list[dict]:
    """Return ``raw_posts`` rows for a list of post_ids.

    t_a212d9d6 Fix #2: the reconciliation step derives source authority
    from the trusted ``raw_posts.platform`` column. When the pipeline
    already holds the post rows in memory (fresh Step 5 with
    ``all_posts`` / ``needing_llm``) we skip the DB lookup; for the
    resume Layer 2 path we make a single batched query here.

    Empty / unknown post_ids are silently skipped — a missing row just
    means the caller did not yet ``upsert_raw_post`` for that id (e.g.
    a test fixture), and the lookup is forgiving on partial state.

    Returns a list of ``raw_posts`` columns as plain dicts.
    """
    cleaned = [str(pid) for pid in post_ids if pid]
    if not cleaned:
        return []
    conn = get_connection()
    try:
        placeholders = ",".join("?" for _ in cleaned)
        rows = conn.execute(
            f"SELECT * FROM raw_posts WHERE id IN ({placeholders})",
            cleaned,
        ).fetchall()
    finally:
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


def is_bahamut_last1_url(url: str | None) -> bool:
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
                23, 59, 59, tzinfo=UTC,
            )
        except ValueError:
            return None

    m = _RE_SLASH_Y.match(token)
    if m:
        try:
            return datetime(
                int(m.group(1)), int(m.group(2)), int(m.group(3)),
                23, 59, 59, tzinfo=UTC,
            )
        except ValueError:
            return None

    m = _RE_SLASH_MD.match(token)
    if m:
        now = _now()
        try:
            return datetime(
                now.year, int(m.group(1)), int(m.group(2)),
                23, 59, 59, tzinfo=UTC,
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
            dt = datetime(int(year), int(month), int(day), 23, 59, 59, tzinfo=UTC)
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
            dt = datetime(int(year), int(month), int(day), 23, 59, 59, tzinfo=UTC)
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
            dt = datetime(now.year, month, day, 23, 59, 59, tzinfo=UTC)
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

    t_a212d9d6 Fix #3: the unique index is now ``COLLATE NOCASE``, so
    case variants of the same code (e.g. ``UP9VYKDG`` vs ``up9vykdg``)
    collapse into a single row. The display value stored on the row is
    the FIRST observation's verbatim spelling — subsequent
    (case-variant) duplicate inserts are rejected without changing the
    canonical row's display.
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


# ── t_a212d9d6 Fix #4: durable multi-source provenance ────────────────────
# When a lower-authority source (e.g. Pocket Tactics) observes a code that
# the higher-authority source (e.g. official Facebook) has already
# canonicalised, the canonical row's reward / expiry / source_url stay
# untouched — but the lower-authority observation is durable recorded in
# ``extracted_code_provenance`` so a later cycle or audit can see "this
# code was independently observed by N sources". The canonical row keeps
# the highest-authority fields; the provenance table accumulates evidence
# without overwriting anything.


def get_code_id_by_canonical_identity(code: str, server: str) -> int | None:
    """Return the ``extracted_codes.id`` for a ``(code, server)`` lookup.

    The lookup uses ``COLLATE NOCASE`` so case variants (and the
    server aliases in :func:`collectors.reconcile_same_cycle.normalize_server`)
    resolve to the same canonical row.

    Returns ``None`` when no row matches.
    """
    # Local import to avoid a circular dependency at module load time
    # (reconcile_same_cycle imports nothing back from storage).
    from collectors.reconcile_same_cycle import (
        normalize_code,
        normalize_server,
    )

    code_n = normalize_code(code or "")
    server_n = normalize_server(server or "")
    if not code_n or not server_n or server_n == "UNKNOWN":
        return None
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT id FROM extracted_codes "
            "WHERE code = ? COLLATE NOCASE AND server = ? COLLATE NOCASE "
            "ORDER BY id ASC LIMIT 1",
            (code_n, server_n),
        ).fetchone()
    finally:
        conn.close()
    return int(row[0]) if row else None


def record_code_provenance(
    code_id: int,
    *,
    source_authority: str,
    post_id: str,
    post_url: str | None = None,
) -> bool:
    """Record a multi-source observation of an existing canonical code.

    Idempotent: a duplicate ``(code_id, post_id)`` is silently swallowed
    (the UNIQUE constraint triggers ``IntegrityError`` → return False).
    The canonical row's data is NEVER modified by this helper.

    Returns True if a new provenance row was inserted, False on duplicate.
    """
    if not code_id or not source_authority or not post_id:
        return False
    conn = get_connection()
    try:
        conn.execute(
            """
            INSERT INTO extracted_code_provenance
                (code_id, source_authority, post_id, post_url)
            VALUES (?, ?, ?, ?)
            """,
            (int(code_id), str(source_authority), str(post_id), post_url),
        )
        conn.commit()
        inserted = True
    except sqlite3.IntegrityError:
        inserted = False
    finally:
        conn.close()
    return inserted


def get_code_provenance(code_id: int) -> list[dict]:
    """Return all provenance rows for a canonical code, newest first.

    Empty list when the code has no provenance yet (only the canonical
    observation).
    """
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT id, code_id, source_authority, post_id, post_url,
                   observed_at
            FROM extracted_code_provenance
            WHERE code_id = ?
            ORDER BY observed_at DESC, id DESC
            """,
            (int(code_id),),
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def insert_extracted_code_with_provenance(
    *,
    post_id: str,
    code: str,
    server: str,
    source_authority: str,
    reward_description: str | None = None,
    expiry_hint: str | None = None,
    code_in_image: bool = False,
    confidence: float | None = None,
    source_url: str | None = None,
    publish_state: str | None = None,
    publish_suppressed_reason: str | None = None,
) -> dict:
    """Insert-or-record-provenance in a single helper.

    Returns a dict with the canonical insert outcome AND the provenance
    outcome so the caller can branch:

      * ``{"inserted": True, "provenance_recorded": False, ...}`` —
        a NEW canonical row was inserted (no existing row to attach
        provenance to).
      * ``{"inserted": False, "provenance_recorded": True, "code_id": N}`` —
        an existing canonical row was preserved, the new observation
        was recorded as provenance.

    The canonical row's fields (reward / expiry / source_url) are NEVER
    modified by the duplicate path; only ``extracted_code_provenance``
    is updated. This honours the "lower-authority observations may add
    provenance but may not overwrite valid higher-authority metadata"
    contract from t_a212d9d6 Fix #4.
    """
    inserted = insert_extracted_code(
        post_id=post_id,
        code=code,
        server=server,
        reward_description=reward_description,
        expiry_hint=expiry_hint,
        code_in_image=code_in_image,
        confidence=confidence,
        source_url=source_url,
        publish_state=publish_state,
        publish_suppressed_reason=publish_suppressed_reason,
    )
    code_id = get_code_id_by_canonical_identity(code, server)
    result: dict = {
        "inserted": bool(inserted),
        "code_id": code_id,
        "provenance_recorded": False,
    }
    if inserted or code_id is None:
        # Fresh insert path: provenance is the canonical row itself.
        # No additional provenance record needed.
        return result
    # Duplicate path: record a provenance row (idempotent on
    # (code_id, post_id)). This preserves the canonical row while
    # accumulating evidence of the new observation.
    result["provenance_recorded"] = record_code_provenance(
        code_id,
        source_authority=source_authority,
        post_id=post_id,
        post_url=source_url,
    )
    return result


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


def count_recent_live_posts(since_minutes: int = 60) -> int:
    """Count DISTINCT live Bluesky posts in the last N minutes.

    Rate-limit source of truth for the publisher: counts distinct
    ``provider_post_id`` values on successful live attempts, so a composite
    batch covering N codes counts as ONE post. The previous
    ``get_published_codes_count_since`` counter (published rows in
    ``extracted_codes``) over-counted composite publishes by the number of
    codes in each batch.
    """
    conn = get_connection()
    (count,) = conn.execute(
        """
        SELECT COUNT(DISTINCT provider_post_id)
        FROM publish_attempts
        WHERE status = 'success'
          AND provider_post_id IS NOT NULL
          AND attempted_at > datetime('now', ?)
        """,
        (f"-{since_minutes} minutes",),
    ).fetchone()
    conn.close()
    return int(count or 0)


def latest_live_success_time() -> str | None:
    """Return ``attempted_at`` of the most recent live successful post.

    Survives process restarts, unlike the publisher's in-memory
    ``_last_post_time`` cache: a freshly started container must not skip
    the min-interval check for its first post.
    """
    conn = get_connection()
    row = conn.execute(
        """
        SELECT MAX(attempted_at)
        FROM publish_attempts
        WHERE status = 'success'
          AND provider_post_id IS NOT NULL
        """
    ).fetchone()
    conn.close()
    return str(row[0]) if row and row[0] else None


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
    cursor_value: str | None = None,
    cursor_json: str | None = None,
    last_seen_post_id: str | None = None,
    last_seen_created_at: str | None = None,
    last_seen_text_snippet: str | None = None,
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
    error: str | None = None,
    source_unavailable: str | None = None,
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
    url: str | None = None,
    raw_json: str | None = None,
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
    prompt_excerpt: str | None = None,
    response_json: str | None = None,
    success: bool = False,
    error_message: str | None = None,
    tokens_used: int | None = None,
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

    P1-A: cross-cycle resume. A post is returned only when it has no durable
    ``llm_post_completions`` row and either has never been attempted or its
    most-recent diagnostic attempt is older than the retry window.

    Recent attempts are skipped to avoid burning the endpoint inside the
    cooldown. Attempt success is diagnostic only: a successful LLM response
    before a persistence crash must become eligible again, while durable
    completion always suppresses resume.
    """
    if retry_window_seconds is None:
        retry_window_seconds = int(getattr(config, "LLM_RETRY_MIN_INTERVAL_SECONDS", 60))
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT rp.* FROM raw_posts rp
        JOIN coarse_filter_results cfr ON rp.id = cfr.post_id
        WHERE cfr.passed = 1
          AND NOT EXISTS (
            SELECT 1 FROM llm_post_completions lc
            WHERE lc.post_id = rp.id
          )
          AND (
            -- Never attempted.
            NOT EXISTS (
              SELECT 1 FROM llm_extraction_attempts le
              WHERE le.post_id = rp.id
            )
            OR
            -- The most-recent diagnostic attempt is older than the retry
            -- window. Success before a persistence crash remains resumable.
            datetime((
              SELECT attempted_at FROM llm_extraction_attempts
              WHERE post_id = rp.id
              ORDER BY id DESC
              LIMIT 1
            )) < datetime('now', ?)
          )
        ORDER BY rp.fetched_at ASC
        LIMIT ?
        """,
        (f"-{retry_window_seconds} seconds", limit),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def mark_llm_post_completions(post_ids: set[str] | list[str] | tuple[str, ...]) -> int:
    """Mark successfully persisted extraction posts as complete.

    The caller invokes this only after ``persist_extractions`` returns.
    Empty IDs are ignored and writes are idempotent.
    """
    ids = sorted({str(pid) for pid in post_ids if pid})
    if not ids:
        return 0
    conn = get_connection()
    conn.executemany(
        "INSERT OR IGNORE INTO llm_post_completions(post_id) VALUES (?)",
        [(pid,) for pid in ids],
    )
    count = conn.total_changes
    conn.commit()
    conn.close()
    return count


def get_llm_post_completions(post_ids: list[str] | None = None) -> set[str]:
    """Return durable completion IDs, optionally restricted to post IDs."""
    conn = get_connection()
    if post_ids is None:
        rows = conn.execute("SELECT post_id FROM llm_post_completions").fetchall()
    else:
        ids = sorted({str(pid) for pid in post_ids if pid})
        if not ids:
            conn.close()
            return set()
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT post_id FROM llm_post_completions WHERE post_id IN ({placeholders})",
            ids,
        ).fetchall()
    conn.close()
    return {str(row["post_id"]) for row in rows}


# ── cleanup ───────────────────────────────────────────────────────────────────

def cleanup_raw_data(now: datetime = None) -> dict:
    """Delete expired raw_json and old LLM attempt payloads. Returns stats."""
    if now is None:
        now = datetime.now(UTC)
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

    # Clear payload fields of old diagnostic LLM attempts. Their timestamps still
    # enforce retry cooldown; durable stage completion lives in llm_post_completions.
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
