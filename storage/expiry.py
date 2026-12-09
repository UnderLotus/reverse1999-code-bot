"""Pure expiry-hint parser normalizing human-readable dates to SQLite UTC timestamps."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

# Compiled regexes for expiry parsing (module-level, compiled once).
_RE_YMD_TIME = re.compile(
    r"(\d{4})[/\-](\d{1,2})[/\-](\d{1,2})"
    r"(?:[T\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?"
    r"(?:([Zz])|([+-])([01]\d):([0-5]\d)|([+-])([01]\d)([0-5]\d)(?![\d\-/]))?)?"
)
_RE_MD_TIME = re.compile(
    r"(?<!\d)(\d{1,2})/(\d{1,2})(?!\d)"
    r"(?:[\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_RE_TZ_OFFSET = re.compile(
    r"(?:UTC|GMT)\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?",
    re.IGNORECASE,
)
_RE_TZ_NAMED = re.compile(r"\b(JST|KST|CST|UTC|GMT)\b", re.IGNORECASE)
_NAMED_TZ_OFFSETS = {
    "JST": 9,
    "KST": 9,
    "CST": 8,
    "UTC": 0,
    "GMT": 0,
}
_RANGE_SPLIT_RE = re.compile(r"(?:[~～]|至|\bto\b)", re.IGNORECASE)
_MD_HYPHEN_RANGE_RE = re.compile(
    r"^\s*(\d{1,2}/\d{1,2}(?:\s+\d{1,2}:\d{2})?)\s*[-–—]\s*"
    r"(\d{1,2}/\d{1,2}(?:\s+\d{1,2}:\d{2})?)\s*$"
)
_YMD_RANGE_RE = re.compile(
    r"(\d{4}[/\-]\d{1,2}[/\-]\d{1,2}"
    r"(?:[T\s]+\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?"
    r"(?:[Zz]|[+-][01]\d:[0-5]\d|[+-][01]\d[0-5]\d(?![\d\-/]))?)?)"
    r"\s*(?:[~～–—]|-|至|\bto\b)\s*"
    r"(\d{4}[/\-]\d{1,2}[/\-]\d{1,2}"
    r"(?:[T\s]+\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?"
    r"(?:[Zz]|[+-][01]\d:[0-5]\d|[+-][01]\d[0-5]\d(?![\d\-/]))?)?)",
    re.IGNORECASE,
)

# Sentinel values that explicitly indicate no expiry / unknown expiry.
_HINT_NEVER = frozenset({"never", "無期限", "無限期", "no expiry", "永久", "无限期"})
_HINT_UNKNOWN = frozenset({"-", "", "unknown", "none", "tbd", "未定"})


def _extract_tz_offset_minutes(text: str) -> int:
    """Extract an explicit timezone offset in minutes from ``text`` (default 0 = UTC)."""
    m = _RE_TZ_OFFSET.search(text)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hours = int(m.group(2))
        minutes = int(m.group(3) or 0)
        return sign * (hours * 60 + minutes)
    m_named = _RE_TZ_NAMED.search(text)
    if m_named:
        return _NAMED_TZ_OFFSETS.get(m_named.group(1).upper(), 0) * 60
    return 0


def _resolve_yearless_md(month: int, day: int, now: datetime) -> int:
    """Resolve the calendar year for a yearless ``M/D`` date across year boundaries.

    - In Nov/Dec, a Jan/Feb hint (e.g. ``1/5`` on Dec 28) refers to ``now.year + 1``.
    - In Jan/Feb, a Nov/Dec hint (e.g. ``12/31`` on Jan 3) refers to ``now.year - 1``.
    - Otherwise use ``now.year``.
    """
    if now.month >= 11 and month <= 2:
        return now.year + 1
    if now.month <= 2 and month >= 11:
        return now.year - 1
    return now.year


def _extract_dates_from_fragment(fragment: str, now: datetime, tz_offset_min: int) -> list[datetime]:
    """Extract all valid UTC datetimes from a date fragment."""
    out: list[datetime] = []
    consumed_spans: list[tuple[int, int]] = []

    for m in _RE_YMD_TIME.finditer(fragment):
        year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        hour = int(m.group(4)) if m.group(4) is not None else 23
        minute = int(m.group(5)) if m.group(5) is not None else 59
        second = int(m.group(6)) if m.group(6) is not None else 59
        # Prefer inline ISO-8601 offset when present (e.g. +08:00, -05:00, +0900, Z).
        if m.group(7) is not None:
            effective_offset_min = 0
        elif m.group(8) is not None:
            sign = 1 if m.group(8) == "+" else -1
            effective_offset_min = sign * (int(m.group(9)) * 60 + int(m.group(10)))
        elif m.group(11) is not None:
            sign = 1 if m.group(11) == "+" else -1
            effective_offset_min = sign * (int(m.group(12)) * 60 + int(m.group(13)))
        else:
            effective_offset_min = tz_offset_min
        try:
            dt = datetime(year, month, day, hour, minute, second, tzinfo=UTC)
            dt = dt - timedelta(minutes=effective_offset_min)
        except ValueError:
            continue
        out.append(dt)
        consumed_spans.append((m.start(), m.end()))

    for m in _RE_MD_TIME.finditer(fragment):
        if any(start <= m.start() < end for start, end in consumed_spans):
            continue
        month, day = int(m.group(1)), int(m.group(2))
        year = _resolve_yearless_md(month, day, now)
        hour = int(m.group(3)) if m.group(3) is not None else 23
        minute = int(m.group(4)) if m.group(4) is not None else 59
        second = int(m.group(5)) if m.group(5) is not None else 59
        try:
            dt = datetime(year, month, day, hour, minute, second, tzinfo=UTC)
            dt = dt - timedelta(minutes=tz_offset_min)
        except ValueError:
            continue
        out.append(dt)

    return out


def parse_expiry_hint(hint: str, *, now: datetime | None = None) -> str | None:
    """Parse a human-readable expiry hint into a SQLite-comparable UTC timestamp.

    Output format is ``YYYY-MM-DD HH:MM:SS`` (UTC), matching SQLite's
    ``datetime('now')`` format so both ``datetime(expiry_parsed)`` and direct
    lexicographical comparisons behave identically.

    Rules:
      * Empty / unknown / permanent sentinels (``never``, ``無期限``, ``-``)
        return ``None`` (never expires).
      * Explicit validity ranges (``7/27~8/2``, ``5/25-5/31``, ``2026/5/1~2026/5/31``,
        ``5/25 至 5/31``) evaluate the **end** of the range as the expiry.
      * Multi-date hints (e.g. ``5/25 6/11`` or ``5/25 4/26``) use the latest
        date: an active code stays publishable until its actual deadline, while
        a hint whose dates are all in the past remains expired.
      * Yearless ``M/D`` handles the Dec→Jan year boundary cleanly.
      * Optional ``HH:MM`` and timezone offsets (``UTC+8``, ``UTC+9``, ``JST``,
        ``UTC-5``, ISO-8601 ``+08:00``/``-05:00``/``+0900``/``Z``) are converted to UTC.
    """
    if not hint:
        return None
    text = str(hint).strip()
    if not text:
        return None
    if text in _HINT_UNKNOWN or text.lower() in _HINT_UNKNOWN:
        return None
    if text in _HINT_NEVER or text.lower() in _HINT_NEVER:
        return None

    ref_now = now if now is not None else datetime.now(UTC)
    tz_offset_min = _extract_tz_offset_minutes(text)

    # 1. Explicit full-date range: "2026/7/27 - 2026/8/2" -> use end date.
    m_ymd_range = _YMD_RANGE_RE.search(text)
    if m_ymd_range:
        end_dates = _extract_dates_from_fragment(m_ymd_range.group(2), ref_now, tz_offset_min)
        if end_dates:
            return max(end_dates).strftime("%Y-%m-%d %H:%M:%S")

    # 2. Explicit M/D hyphen range: "7/27-8/2" -> use end date.
    m_md_range = _MD_HYPHEN_RANGE_RE.match(text)
    if m_md_range:
        end_dates = _extract_dates_from_fragment(m_md_range.group(2), ref_now, tz_offset_min)
        if end_dates:
            return max(end_dates).strftime("%Y-%m-%d %H:%M:%S")

    # 3. Tilde / Chinese range separator: "7/27~8/2", "5/25～5/31", "5/25 至 5/31" -> use end segment.
    if _RANGE_SPLIT_RE.search(text):
        parts = [p.strip() for p in _RANGE_SPLIT_RE.split(text) if p.strip()]
        if len(parts) >= 2:
            end_dates = _extract_dates_from_fragment(parts[-1], ref_now, tz_offset_min)
            if end_dates:
                return max(end_dates).strftime("%Y-%m-%d %H:%M:%S")

    # 4. General extraction: single date or multi-date hint -> take latest date.
    dates = _extract_dates_from_fragment(text, ref_now, tz_offset_min)
    if not dates:
        return None
    return max(dates).strftime("%Y-%m-%d %H:%M:%S")
