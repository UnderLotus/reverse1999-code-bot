"""
R1999 Code Bot v2 — Deterministic Fandom GL ``Promotional_Code`` parser.

Fandom wiki pages for Reverse: 1999 typically structure promotional
codes as either:
  * Two headed sections (``Active`` / ``Current`` and ``Expired`` /
    ``Inactive``), each containing a table of (code, reward, expiry),
    OR
  * A single flat table with a ``Status`` column whose value is
    ``Active`` / ``Expired`` / similar.

Per ``docs/research_v1_improvements.md`` §主題 3 §3:

  > Fandom 的優點是 Wiki 型頁面通常有 Current / Expired 或 table 結構，
  > 適合 deterministic parser；比 SEO 攻略頁更接近社群資料表。它可產出
  > GL code、狀態、可能的 reward / expiry。

  > Fandom 的風險是 HTML 噪音與廣告重，class 名可能變動；同時 Wiki 內容
  > 由社群維護，可能比官方慢。

The parser therefore makes the per-row ``status`` field its central
output and never assumes that "no expiry tag" implies "active" — a
row in an ``Expired`` section, or a row whose ``Status`` column says
``Expired``, is tagged ``"expired"`` and the synthetic post is
flagged with ``_fandom_expired_rows`` so the calling collector /
storage layer can refuse to insert those rows into the publish
queue.

Output shape
------------
A list of dicts:

    {
      "code": <str>,
      "server": "GL",
      "reward_description": <str>,
      "expiry_hint": <str>,
      "expiry_format": <str>,
      "source_url": <str>,
      "status": "active" | "expired",
    }

Expired rows ARE still emitted (the parser does not silently drop
them) so the storage layer can decide whether to keep them as audit
data or refuse to insert. The collector's ``fetch_recent_posts``
attaches ``_fandom_expired_rows`` / ``_fandom_active_rows`` counts
to the synthetic post so main.py's resume / publish-eligibility
filters can refuse to publish them.
"""

from __future__ import annotations

import logging
import re
from typing import Optional

from bs4 import BeautifulSoup, Tag

logger = logging.getLogger(__name__)


# ── Regex catalogue ────────────────────────────────────────────────────────

# Headings that mark a "still-valid" section. Matched case-insensitively.
_ACTIVE_HEADING_RE = re.compile(
    r"(?:^|\b)(?:active|current|new|valid|redeemable|available)(?:\b|$)",
    re.IGNORECASE,
)

# Headings that mark an "expired" section.
_EXPIRED_HEADING_RE = re.compile(
    r"(?:^|\b)(?:expired|inactive|past|invalid|unavailable|old)(?:\b|$)",
    re.IGNORECASE,
)

# Header labels for the (code, reward, expiry) columns. Matched
# case-insensitively against ``<th>`` text.
_CODE_HEADER_TOKENS = ("code", "promo", "promotional", "code name", "code/name")
_REWARD_HEADER_TOKENS = (
    "reward", "description", "details", "rewards",
    "contents", "content", "prize", "summary",
)
_EXPIRY_HEADER_TOKENS = (
    "expiry", "expires", "expiration", "until", "end",
    "valid until", "end date", "validity",
)
_STATUS_HEADER_TOKENS = ("status", "state", "availability")

# Per-row status cell values. Matched as whole-word (case-insensitive).
_ACTIVE_STATUS_RE = re.compile(r"^\s*(active|current|new|valid|redeemable)\s*$", re.IGNORECASE)
_EXPIRED_STATUS_RE = re.compile(r"^\s*(expired|inactive|past|invalid|unavailable)\s*$", re.IGNORECASE)

# Strong code signal: ASCII letters (any case) + digits + dots + dashes.
# Per ``t_e99d6284`` body item 6 the live ``reverse-1999.fandom.com``
# H3 "Current" subsection contains mixed-case codes
# (``AtomicHeartCollab0723``, ``OpenSesame``, ``FreshStart``). The
# previous uppercase-only regex silently dropped those rows so the
# parser emitted a non-empty but incomplete active set. Accept both
# uppercase and mixed-case ASCII codes (digits + dots + dashes still
# allowed in either case).
_CODE_ALNUM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-_]{3,29}$")
_HAS_CJK_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff\u4e00-\u9fff]")

# No-expiry / expiry formats
_NO_EXPIRY_RE = re.compile(r"^[-—–―]{1,3}$|^(n/a|none|never|未定|なし|無し|無期限)$")
_DATE_SLASH_MD_RE = re.compile(r"^(\d{1,2})/(\d{1,2})$")
_DATE_SLASH_YMD_RE = re.compile(r"^(\d{4})/(\d{1,2})/(\d{1,2})$")
_DATE_DASH_YMD_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_DATE_RANGE_RE = re.compile(
    r"^\s*(\d{1,2})/(\d{1,2})\s*[~\-～]\s*(\d{1,2})/(\d{1,2})\s*$"
)


# ── Helpers ────────────────────────────────────────────────────────────────

def _classify_expiry(text: str) -> tuple[str, str]:
    s = (text or "").strip()
    if not s:
        return "", "unknown"
    if _NO_EXPIRY_RE.match(s):
        return "-", "no_expiry"
    if _DATE_DASH_YMD_RE.match(s):
        return s, "date"
    if _DATE_SLASH_YMD_RE.match(s):
        return s, "date"
    if _DATE_RANGE_RE.match(s):
        return s, "date_range"
    if _DATE_SLASH_MD_RE.match(s):
        return s, "date"
    return s, "unknown"


def _is_gl_code(text: str) -> bool:
    """True iff ``text`` looks like a valid GL redeem code.

    Same shape as the JP predicate, but tuned for English-only GL
    codes. ``Reverse: 1999`` GL codes are typically uppercase ASCII
    alphanumeric (``SOULTRAIL``, ``HUMMINGBIRDHEART``) — kana/kanji
    codes on GL are rare. We accept a CJK-only code as a fallback
    for the rare wiki edit that includes one.
    """
    if not text:
        return False
    if any(ch.isspace() for ch in text):
        return False
    if len(text) > 30:
        return False
    if _CODE_ALNUM_RE.match(text):
        return True
    # Fallback: short CJK with no whitespace
    if _HAS_CJK_RE.search(text):
        return True
    return False


def _header_label_map(table: Tag) -> dict[str, int]:
    mapping: dict[str, int] = {}
    head_row = table.find("thead")
    if head_row is not None:
        row = head_row.find("tr")
    else:
        row = None
        for tr in table.find_all("tr"):
            if tr.find("th"):
                row = tr
                break
    if row is None:
        return mapping
    for idx, cell in enumerate(row.find_all(["th", "td"])):
        text = cell.get_text(strip=True).lower()
        if not text:
            continue
        if any(tok in text for tok in _REWARD_HEADER_TOKENS):
            mapping["reward"] = idx
        if any(tok in text for tok in _EXPIRY_HEADER_TOKENS):
            mapping["expiry"] = idx
        if any(tok in text for tok in _STATUS_HEADER_TOKENS):
            mapping["status"] = idx
        if any(tok in text for tok in _CODE_HEADER_TOKENS):
            mapping["code"] = idx
    return mapping


def _status_from_section(heading: Optional[Tag]) -> Optional[str]:
    """Read the section heading's text and return ``"active"`` /
    ``"expired"`` / ``None``.

    ``None`` means "no section status was determined" — the parser
    will then fall back to the per-row ``Status`` column.
    """
    if heading is None:
        return None
    text = heading.get_text(strip=True)
    if not text:
        return None
    if _EXPIRED_HEADING_RE.search(text):
        return "expired"
    if _ACTIVE_HEADING_RE.search(text):
        return "active"
    return None


def _status_from_cell(text: str) -> Optional[str]:
    s = (text or "").strip()
    if not s:
        return None
    if _EXPIRED_STATUS_RE.match(s):
        return "expired"
    if _ACTIVE_STATUS_RE.match(s):
        return "active"
    return None


def _find_section_heading_before(table: Tag) -> Optional[str]:
    """Walk back from ``table`` in document order to find the most
    recent ``<h2>`` / ``<h3>`` heading and classify it."""
    # ``find_previous`` is the simplest correct walk; Fandom wikis
    # place the section heading immediately before the table.
    for tag_name in ("h2", "h3"):
        prev = table.find_previous(tag_name)
        if prev is not None:
            status = _status_from_section(prev)
            if status is not None:
                return status
    return None


def _extract_row(
    cells: list,
    header_map: dict[str, int],
    section_status: Optional[str],
    source_url: str,
) -> Optional[dict]:
    code_idx = header_map.get("code", 0)
    if code_idx >= len(cells):
        code_idx = 0
    code = cells[code_idx].get_text(separator=" ", strip=True)
    if not code or not _is_gl_code(code):
        return None

    # Reward column
    reward_idx = header_map.get("reward")
    reward = ""
    if reward_idx is not None and reward_idx < len(cells):
        reward = cells[reward_idx].get_text(separator=" ", strip=True)

    # Expiry column
    expiry_idx = header_map.get("expiry")
    expiry_text = ""
    if expiry_idx is not None and expiry_idx < len(cells):
        expiry_text = cells[expiry_idx].get_text(separator=" ", strip=True)
    expiry_hint, expiry_format = _classify_expiry(expiry_text)

    # Status: prefer per-row cell, then fall back to section heading
    status_idx = header_map.get("status")
    status: Optional[str] = None
    if status_idx is not None and status_idx < len(cells):
        status = _status_from_cell(cells[status_idx].get_text(separator=" ", strip=True))
    if status is None:
        status = section_status
    if status is None:
        # No status signal at all → default to active. The wiki page
        # is structurally ambiguous in this case and an "active"
        # default keeps the parser conservative (publishable rows
        # flow downstream; expired rows are filtered at the queue
        # stage via ``expiry_parsed`` or the formatter's manual flag).
        status = "active"

    return {
        "code": code,
        "server": "GL",
        "reward_description": reward,
        "expiry_hint": expiry_hint,
        "expiry_format": expiry_format,
        "source_url": source_url,
        "status": status,
    }


# ── Public API ─────────────────────────────────────────────────────────────

def parse_fandom_page(html: str, source_url: str = "") -> list[dict]:
    """Parse a Fandom GL Promotional Code page into rows.

    Returns a list of dicts shaped per the module docstring. Empty
    list when no table / no candidate rows are found — the caller is
    expected to LLM-fallback in that case.
    """
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")

    rows: list[dict] = []
    seen_codes: set[str] = set()
    for table in soup.find_all("table"):
        header_map = _header_label_map(table)
        if not header_map:
            # No recognisable header row — skip the table. A bare
            # table with no header is almost always a layout / nav
            # artefact in Fandom's HTML.
            continue
        section_status = _find_section_heading_before(table)
        for tr in table.find_all("tr"):
            cells = tr.find_all(["td", "th"])
            if not cells:
                continue
            # Skip header rows (only <th> cells)
            if all(c.name == "th" for c in cells):
                continue
            row = _extract_row(cells, header_map, section_status, source_url)
            if row is None:
                continue
            if row["code"] in seen_codes:
                continue
            seen_codes.add(row["code"])
            rows.append(row)

    return rows


def to_extraction_results(
    rows: list[dict],
    post: dict,
    *,
    include_expired: bool = False,
) -> list[dict]:
    """Convert parser rows into the LLM-style extraction shape.

    ``include_expired=False`` (default) drops expired rows from the
    returned list so they cannot enter the publish queue. This is
    the contract called out in the task body:

      > 有 collector/parser 測試覆蓋 Fandom GL fixture，能區分
      > active/current 與 expired，過期碼不進 publish queue 或不標為
      > 可發布。

    Set ``include_expired=True`` when the caller wants to keep
    expired rows as audit data (e.g. the audit agent's
    verification pass).
    """
    if not rows:
        return []
    post_id = str(post.get("id", ""))
    fallback_url = str(post.get("url", ""))
    out: list[dict] = []
    for row in rows:
        if (not include_expired) and row.get("status") == "expired":
            continue
        out.append({
            "post_id": post_id,
            "has_code": True,
            "codes_found": [row["code"]],
            "server": "GL",
            "reward_description": row.get("reward_description", "") or "",
            "expiry_hint": row.get("expiry_hint", "") or "",
            "code_in_image": False,
            "confidence": 1.0,
            "source_url": row.get("source_url") or fallback_url,
        })
    return out


__all__ = [
    "parse_fandom_page",
    "to_extraction_results",
]
