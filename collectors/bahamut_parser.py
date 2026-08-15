"""
R1999 Code Bot v2 — Deterministic Bahamut section parser.

Parses a single Bahamut first-floor per-server section (TW / JP / GL) into
``(code, server, expiry_hint)`` triples using a line-oriented state machine.
The parser is the PRIMARY extractor for split-section posts; the LLM only runs
on a post if the parser returns zero codes for that post.

Section structure (per server), as observed in the SeSe 兌換碼集中串 thread:

    兌換期限                          ← header line, skipped
    <code-or-description>            ← line N
    <expiry>                         ← line N+1: '5/25', '5/25~5/31', or '-'
    <code-or-description>            ← line N+2
    <expiry>                         ← line N+3
    ...

Three line kinds are recognized as codes:

  Tier 1 (ASCII alphanumeric): ``T7DY9VEF``, ``2.5ANNIVCELEBRATION``,
  ``GACHAGAMING1999``.  Applies to all servers.

  Tier 2 (Japanese kana / kanji / mixed): ``長生の門``, ``2.5アニバーサリー記念``,
  ``バタフライ効果``.  Applies ONLY to JP server — TW / GL codes are always
  English / digits in the SeSe list, so Chinese-looking lines on TW / GL are
  event descriptions and must NOT be extracted.

  Lines starting with ``*`` (e.g. ``*週一補給福利``) are explicitly marked as
  descriptions and are always skipped.

Lines classified as 'noise' (board navigation, view counts, hashtags) appear
after the last entry; they are ignored.

Line-break joining: when a server's section wraps a multi-segment code across
two adjacent lines (only the JP section does this — e.g. ``雪`` + ``に残る跡``
both on the JP 4/30 entry), the parser concatenates adjacent code candidates
that are not separated by an expiry line.
"""

from __future__ import annotations

import logging
import re
from typing import Literal

logger = logging.getLogger(__name__)


# ── Regex catalogue ────────────────────────────────────────────────────────

# Section header words — Chinese for "redemption deadline / redemption code".
_HEADER_RE = re.compile(r"^[\u4e00-\u9fff]{0,3}兌換")

# Strong code signal: uppercase ASCII letters, digits, and dots.
# 4-30 chars (R1999 codes are 4-20; allow 30 for safety margin).
_CODE_ALNUM_RE = re.compile(r"^[A-Z0-9][A-Z0-9.]{3,29}$")

# Anything that contains a Japanese kana, kanji, or CJK punct.
# We use a positive lookbehind to require AT LEAST ONE non-ASCII letter.
_HAS_CJK_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff\u4e00-\u9fff]")

# Single-line expiry: '5/25', '12/3', etc.
_DATE_RE = re.compile(r"^(\d{1,2})/(\d{1,2})$")

# Date range: '5/25~5/31', '5/25-5/31', '5/25 ～ 5/31' (with optional spaces).
_DATE_RANGE_RE = re.compile(
    r"^\s*(\d{1,2})/(\d{1,2})\s*[~\-～]\s*(\d{1,2})/(\d{1,2})\s*$"
)

# No-expiry marker: '-', '--', '---', '———', etc.
_NO_EXPIRY_RE = re.compile(r"^[-—–\-]{1,3}$")


LineKind = Literal[
    "header", "code_t1", "code_t2", "date", "date_range", "no_expiry",
    "description", "noise",
]

# Maximum length of a single code fragment / joined code.
_MAX_CODE_LEN = 30


def _classify_line(line: str, server: str) -> LineKind:
    """
    Classify a single stripped line from a Bahamut section.

    Server-aware: ``code_t2`` is only returned for JP. For TW / GL, a line
    containing only CJK characters is treated as ``description`` and a line
    containing mixed CJK + ASCII is treated as ``noise`` (we cannot trust it
    as a real code on TW / GL).
    """
    s = line.strip()
    if not s:
        return "header"  # blank lines are reset triggers; same handling
    if s.startswith("*"):
        return "description"
    if _HEADER_RE.match(s):
        return "header"
    if _CODE_ALNUM_RE.match(s):
        return "code_t1"
    if _NO_EXPIRY_RE.match(s):
        return "no_expiry"
    if _DATE_RANGE_RE.match(s):
        return "date_range"
    if _DATE_RE.match(s):
        return "date"

    # Has CJK content?
    if _HAS_CJK_RE.search(s):
        if server == "JP":
            # JP server has Japanese kana / kanji codes (e.g. 長生の門,
            # バタフライ効果). Allow these as code candidates.
            if len(s) <= _MAX_CODE_LEN:
                return "code_t2"
            return "noise"
        # TW / GL: pure CJK lines are event descriptions, not codes.
        return "description"

    # Anything else (mixed CJK + ASCII on non-JP, or pure symbols): noise.
    return "noise"


def parse_bahamut_section(section_text: str, server: str) -> list[dict]:
    """
    Parse a single per-server section text into (code, server, expiry) triples.

    The state machine is line-based:

    * Lines that classify as ``code_t1`` or ``code_t2`` are buffered.
    * Consecutive code fragments are concatenated (joined with a single space)
      until an ``expiry`` line is seen; that line ends the entry.
    * Header / description / noise lines reset the buffer.
    * A buffered code that never sees an expiry is emitted with empty
      ``expiry_hint`` and ``expiry_format='none'``.

    Args:
        section_text: One server's text (already split by
            ``collectors.bahamut_collector.split_bahamut_sections``).
        server: One of ``'TW'``, ``'JP'``, ``'GL'``.

    Returns:
        List of ``{code, server, expiry_hint, expiry_format}`` dicts.
        ``expiry_format`` is one of ``'date'``, ``'date_range'``, or ``'none'``.
    """
    results: list[dict] = []
    buffer: list[str] = []

    def _flush_buffer(expiry_hint: str, expiry_format: str) -> None:
        """Emit a buffered code if any, and reset the buffer."""
        nonlocal buffer
        if not buffer:
            return
        # No separator: in the JP multi-line case (e.g. 雪 + に残る跡 → 雪に残る跡)
        # the source HTML has <br> between fragments with no whitespace, so
        # concatenating without a separator produces the verbatim code the
        # player types in-game.
        joined = "".join(buffer).strip()
        if not joined or len(joined) > _MAX_CODE_LEN:
            buffer = []
            return
        results.append({
            "code": joined,
            "server": server,
            "expiry_hint": expiry_hint,
            "expiry_format": expiry_format,
        })
        buffer = []

    for raw_line in section_text.splitlines():
        kind = _classify_line(raw_line, server)

        if kind in ("code_t1", "code_t2"):
            stripped = raw_line.strip()
            if stripped:
                buffer.append(stripped)
            continue

        if kind == "date":
            _flush_buffer(raw_line.strip(), "date")
            continue
        if kind == "date_range":
            _flush_buffer(raw_line.strip(), "date_range")
            continue
        if kind == "no_expiry":
            _flush_buffer("-", "none")
            continue

        # header / description / noise → break the chain.
        # Emit any pending buffered code as no-expiry, then reset.
        _flush_buffer("", "none")

    # Tail: emit any remaining buffered code as no-expiry.
    _flush_buffer("", "none")

    return results


def render_bahamut_rows(rows: list[dict], server: str) -> str:
    """Render parsed rows into the canonical line grammar accepted by the parser.

    Baseline filtering operates on structured rows, but the durable pipeline and
    resume path persist post text.  This renderer is the lossless bridge between
    those representations: every logical row gets an explicit boundary so two
    adjacent codes cannot be mistaken for JP line-wrap fragments.

    The caller should enforce the codec invariant after rendering::

        parse_bahamut_section(render_bahamut_rows(rows, server), server) == rows

    ``expiry_hint=''`` is represented by a blank boundary, while the parser's
    normalized no-expiry marker is preserved as ``-``.  Date and date-range
    hints are preserved verbatim.
    """
    lines: list[str] = []
    for index, row in enumerate(rows):
        code = str(row.get("code") or "").strip()
        row_server = str(row.get("server") or "")
        expiry_hint = str(row.get("expiry_hint") or "").strip()
        expiry_format = str(row.get("expiry_format") or "")

        if not code:
            raise ValueError(f"row {index} has an empty code")
        if row_server != server:
            raise ValueError(
                f"row {index} server mismatch: {row_server!r} != {server!r}"
            )
        if _classify_line(code, server) not in ("code_t1", "code_t2"):
            raise ValueError(f"row {index} code is not renderable: {code!r}")

        if expiry_format == "date":
            if not _DATE_RE.match(expiry_hint):
                raise ValueError(f"row {index} has an invalid date hint")
            boundary = expiry_hint
        elif expiry_format == "date_range":
            if not _DATE_RANGE_RE.match(expiry_hint):
                raise ValueError(f"row {index} has an invalid date-range hint")
            boundary = expiry_hint
        elif expiry_format == "none":
            if expiry_hint not in ("", "-"):
                raise ValueError(f"row {index} has an invalid no-expiry hint")
            boundary = expiry_hint
        else:
            raise ValueError(
                f"row {index} has an unsupported expiry format: {expiry_format!r}"
            )

        lines.extend((code, boundary))

    return "\n".join(lines)


def to_extraction_results(
    pairs: list[dict],
    post: dict,
) -> list[dict]:
    """
    Convert ``parse_bahamut_section`` output into the LLM-style extraction
    result shape expected by the downstream pipeline.

    The shape matches the per-post entry of the LLM JSON contract:

        {
          "post_id": <str>,
          "has_code": True,
          "codes_found": [<str>, ...],
          "server": "GL|JP|TW|UNKNOWN",
          "reward_description": "",
          "expiry_hint": <str>,
          "code_in_image": False,
          "confidence": 1.0,    # deterministic → always 1.0
          "source_url": <str>,
        }

    IMPORTANT (t_e144dda2 Blocker B1):
        Each parsed pair is emitted as its own extraction result. Carrying
        multiple codes under a single ``codes_found`` would force main.py's
        per-code insert loop to share that item's ``expiry_hint`` across
        every code, collapsing N distinct per-pair expiries into one and
        corrupting the DB. Emitting one item per pair keeps the
        ``expiry_hint`` aligned with the single code it describes.

        The downstream LLM contract is preserved: a LLM response that
        happens to include multiple codes in one ``codes_found`` array is
        still accepted (main.py will iterate ``codes_found`` and use that
        item's ``expiry_hint`` for all of them). The change is local to
        the deterministic parser path, which is what audit B1 flagged.
    """
    if not pairs:
        return []

    post_id = str(post.get("id", ""))
    source_url = str(post.get("url", ""))
    # All pairs share the same server (the post's own server, set by the
    # collector's section split). Use the post's server field as canonical.
    server = str(post.get("server", pairs[0].get("server", "UNKNOWN")))

    # Per-pair emit: one extraction item per parsed (code, expiry) pair.
    # ``expiry_hint`` defaults to "" for a pair that lost its expiry line
    # (e.g. a code followed by EOF), matching the parser's own
    # ``_flush_buffer("", "none")`` tail behavior.
    results: list[dict] = []
    for p in pairs:
        results.append({
            "post_id": post_id,
            "has_code": True,
            "codes_found": [p["code"]],
            "server": server,
            "reward_description": "",
            "expiry_hint": p.get("expiry_hint", "") or "",
            "code_in_image": False,
            "confidence": 1.0,
            "source_url": source_url,
        })
    return results


# Server key used in main flow. Re-exported so callers do not have to import
# from the collector module.
SERVER_KEYS = ("TW", "JP", "GL")


__all__ = [
    "parse_bahamut_section",
    "render_bahamut_rows",
    "to_extraction_results",
    "SERVER_KEYS",
    "_classify_line",
]
