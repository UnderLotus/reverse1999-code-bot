"""
R1999 Code Bot v2 — Same-cycle reconciliation helper.

Per ``t_e99d6284`` body item 4: ``Before storage insertion, reconcile
same-cycle duplicate (normalized code, server) observations by source
authority and field quality so an incomplete Bahamut row cannot beat a
complete official Facebook row.``

The reconciler takes the list of cycle observations
(one per source per ``(code, server)`` bucket) and returns the merged
list of winning rows — one row per ``(code, server)``, the row with
the highest source authority, ties broken by field-quality score.

This module is intentionally a pure function — no DB writes, no
network calls, no logging. The caller in ``main.py`` Step 5 applies
the output to ``db.insert_extracted_code`` (the storage layer's
``(code, server)`` unique index will then naturally reject any
duplicate inserts from the losing sources, so they don't end up in
the publish queue twice).

Output contract
---------------
``reconcile_same_cycle_observations(rows)`` returns a list of dicts
where each dict is one of the input rows verbatim (i.e. it picks the
winning row rather than synthesising a new one). The caller can pass
these directly to ``db.insert_extracted_code`` after attaching a
``post_id``.
"""

from __future__ import annotations

import re
from datetime import date

from collectors.source_authority import rank_for_authority

# ── Canonical identity normalization (t_a212d9d6 Fix #3) ─────────────────
# R1999 redeem codes are documented as uppercase ASCII, but live posts
# occasionally arrive with case variants (e.g. ``up9vykdg`` from a copy-paste,
# ``Up9VyKdg`` from a re-typed form). The ``(code, server)`` SQLite unique
# index is case-sensitive (default ``BINARY`` collation), so two case
# variants of the same code produce two distinct rows AND two distinct
# publication cycles. The reconciler must collapse them into a single
# bucket, and the storage layer must store them under a single canonical
# row so the dedup invariant holds.
#
# Display value: the original input is preserved verbatim on the canonical
# row (reconciler picks a winner and keeps the winner's spelling), so an
# operator reading the ``Sources:`` footer still sees the original
# casing. Normalization is only used for bucketing and SQLite lookups.

_SERVER_ALIASES: dict[str, str] = {
    # GL family — Pocket Tactics + Fandom + future EN providers.
    "GL": "GL", "EN": "GL", "GLOBAL": "GL",
    # JP family — Wikiru + future JP providers.
    "JP": "JP", "JAPAN": "JP", "日本語": "JP",
    # TW family — Facebook / Twitter / Bahamut TW.
    "TW": "TW", "台灣": "TW", "繁體": "TW", "TWN": "TW", "ZH-TW": "TW",
}


def normalize_server(server: str) -> str:
    """Return the canonical server key for any case/alias variant.

    Rules (in order):

      1. Empty / whitespace-only → ``"UNKNOWN"`` (the same sentinel the
         legacy code already used).
      2. Strip whitespace, ``upper()``.
      3. Known aliases (EN → GL, 台灣 → TW, etc.) collapse to the
         canonical key.
      4. Anything else stays uppercased — the canonical set is
         ``{GL, JP, TW, UNKNOWN}``; an unknown server still gets a
         stable form so the dedup bucket key is deterministic.

    The storage layer uses the same function when reading existing
    ``extracted_codes.code`` rows, so a legacy ``TW`` row and a new
    ``tw`` insert collapse to one canonical identity.
    """
    if not server:
        return "UNKNOWN"
    s = str(server).strip().upper()
    if not s:
        return "UNKNOWN"
    return _SERVER_ALIASES.get(s, s)


def normalize_code(code: str) -> str:
    """Return the canonical case-folded code used for bucketing and dedup.

    R1999 redeem codes are documented as uppercase ASCII; live posts
    occasionally arrive lowercased or mixed-case from copy-paste,
    auto-complete, or re-typed forms. The canonical identity for
    bucketing is ``code.upper()``. Whitespace is stripped.
    Empty / non-string input returns ``""`` so callers can skip the row.

    The display value (``code`` column) is preserved verbatim from the
    winning observation, so the formatter still renders the original
    casing the operator / player sees in-game.
    """
    if not code:
        return ""
    return str(code).strip().upper()


# ── Field-quality scoring ──────────────────────────────────────────────────


def score_field_quality(row: dict) -> int:
    """Score the per-row field quality for use as a tiebreaker.

    Awards one point per *usable* field. Unparseable / sentinel
    values (``"never"``, ``""``, ``"-"``) do NOT earn the point — we
    want completeness to reflect "fields an operator would trust",
    not mere presence.

    Scoring:
      * parseable expiry_hint (YYYY/M/D shape, or "YYYY-MM-DD") → +1
      * non-empty reward_description → +1
      * non-empty source_url → +1

    Args:
        row: cycle observation dict.

    Returns:
        Integer score in the range ``[0, 3]``.
    """
    score = 0
    expiry = (row.get("expiry_hint") or "").strip()
    if expiry and _is_usable_expiry(expiry):
        score += 1
    if (row.get("reward_description") or "").strip():
        score += 1
    if (row.get("source_url") or "").strip():
        score += 1
    return score


_PARSEABLE_DATE_RE = re.compile(
    r"^(\d{4})[/\-](\d{1,2})[/\-](\d{1,2})"
)
# Sentinels / known-unparseable hints. ``never`` / "TBD" should NOT
# inflate the field-quality score.
_USELESS_EXPIRY = frozenset({
    "never", "none", "-", "tbd", "未定", "無期限", "无限期",
    "no expiry", "永久", "unknown",
})


def _is_usable_expiry(value: str) -> bool:
    """Return True iff ``value`` is a date-shaped string that
    ``db.parse_expiry_hint`` would resolve to a real timestamp.
    """
    if not value:
        return False
    if value.lower() in {s.lower() for s in _USELESS_EXPIRY}:
        return False
    if _PARSEABLE_DATE_RE.match(value):
        # Final guard: the date must be a real calendar date.
        try:
            m = _PARSEABLE_DATE_RE.match(value)
            # Calendar-day validation only — no time-of-day, no timezone.
            date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return True
        except ValueError:
            return False
    return False


# ── Single-bucket winner picker ────────────────────────────────────────────


def choose_best_observation(rows: list[dict]) -> dict | None:
    """Return the winning row from a list of observations of the
    same ``(code, server)`` bucket.

    Sort key: ``(authority_rank ASC, -field_quality)``. The first row
    after sort wins. ``None`` is returned only when the input is empty
    — every other input has a winner, even if every row is missing
    metadata (in which case the first one wins by insertion order —
    deterministic, but operator should avoid feeding in zero-metadata
    rows).
    """
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0]
    keyed = sorted(
        rows,
        key=lambda r: (
            rank_for_authority(r.get("source_authority", "") or ""),
            -score_field_quality(r),
        ),
    )
    return keyed[0]


# ── Cycle aggregator ───────────────────────────────────────────────────────


def reconcile_same_cycle_observations(rows: list[dict]) -> list[dict]:
    """Aggregate cycle observations into one row per ``(code, server)``.

    Args:
        rows: list of cycle observation dicts. Each dict must carry
            at least ``code`` and ``server``; for the
            source-authority ladder to do anything useful the row
            should also carry ``source_authority``.

    Returns:
        A new list containing the winning row for each
        ``(code, server)`` bucket. Loser rows are dropped (the
        storage layer's unique index would reject them anyway, but
        we save a round-trip by not even trying). The output preserves
        the field values from the winning row verbatim so the
        formatter / publisher see the same data as the source.

    t_a212d9d6 Fix #3: ``code`` is case-folded via
    :func:`normalize_code` and ``server`` via :func:`normalize_server`
    before the bucket key is built, so ``UP9VYKDG/TW`` and
    ``up9vykdg/tw`` collapse into the same bucket. The
    storage-layer ``(code, server)`` unique index uses
    ``COLLATE NOCASE`` so SQLite enforces the same dedup invariant
    on the persisted row.
    """
    if not rows:
        return []
    buckets: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        code = normalize_code(r.get("code") or "")
        server = normalize_server(r.get("server") or "")
        if not code or not server or server == "UNKNOWN":
            # Skip rows that don't carry the dedup key. The caller's
            # extractor is supposed to set both; an empty value here
            # means the row should never have reached the
            # reconciler.
            continue
        buckets.setdefault((code, server), []).append(r)
    merged: list[dict] = []
    for bucket_rows in buckets.values():
        winner = choose_best_observation(bucket_rows)
        if winner is not None:
            merged.append(winner)
    return merged


__all__ = [
    "normalize_code",
    "normalize_server",
    "score_field_quality",
    "choose_best_observation",
    "reconcile_same_cycle_observations",
]
