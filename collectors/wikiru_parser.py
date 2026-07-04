"""
R1999 Code Bot v2 — Deterministic Wikiru JP redemption-code parser.

Wikiru's ``https://reverse1999.wikiru.jp/?交換コード`` page is a JP
wiki that lists redemption codes in a structured table — usually one
row per code with three columns: code, reward, expiry. The page also
contains navigation, recent-update tables, comment blocks, and
collapsed sections that are NOT redemption codes.

Per ``docs/research_v1_improvements.md`` §主題 3 §2:

  > Wikiru 的優點是頁面主題單一、日文 code / reward / expiry 通常在同一
  > wiki 條目或 comment 區附近，適合 deterministic HTML parser。它不是第一
  > 手官方來源，但作為穩定補充，優先級高於搜尋引擎結果與 SEO 攻略頁。

  > Wikiru 的風險是 wiki HTML 會有導航、歷史 event 表、comment、折疊區，
  > 不能整頁交給 LLM 當 primary。parser 應先鎖定交換コード頁中的表格或
  > 明確 code/reward pattern，再將不確定區塊丟 fallback。

This module is the PRIMARY extractor for Wikiru JP — when it returns
zero rows, the calling collector should fall back to LLM extraction on
the bounded wiki-table excerpt (the rest of the HTML noise stays out of
the LLM context).

Parser strategy
---------------
1. Anchor on a heading or table caption that matches ``交換コード`` /
   ``コード一覧`` / ``コード表`` — only look at tables that appear AFTER
   one of those anchors in document order.
2. From those tables, take every ``<tr>`` whose first non-empty cell is
   a redemption-code candidate. A candidate is a non-empty string of
   1–30 characters that contains at least one ASCII letter or digit OR
   is a recognisable JP code (kana / kanji / punctuation mixture).
3. From the same row, capture the remaining cells into
   ``reward_description`` and ``expiry_hint`` by header label when
   available, falling back to column index otherwise.

Per the audit's separator-semantic rule (t_8d2585d2 / Step 5 prompt
work) the parser does NOT split a ``code — reward`` value: it expects
the wiki table to have already separated them into columns. A row
where the first cell contains both a code and free-text reward is
treated as a single-code row whose ``reward_description`` is the part
after the first separator (``—`` / ``-`` / ``:`` / ``：``). This matches
the Step 5 post-processor behaviour without duplicating the rule.

Output shape
------------
A list of dicts:

    {
      "code": <str>,                  # redemption code, 1–30 chars
      "server": "JP",
      "reward_description": <str>,   # empty string when absent
      "expiry_hint": <str>,          # empty string when absent
      "expiry_format": <str>,        # one of "date", "date_range",
                                     # "no_expiry", "unknown" — see
                                     # storage.db.parse_expiry_hint
                                     # for accepted formats
      "source_url": <str>,           # the URL passed to the parser
    }

The shape matches what ``collectors.bahamut_parser.to_extraction_results``
produces, so downstream LLM-batching / coarse-filter paths accept the
output without translation.
"""

from __future__ import annotations

import logging
import re
from typing import Optional

from bs4 import BeautifulSoup, Tag

logger = logging.getLogger(__name__)


# ── Regex catalogue ────────────────────────────────────────────────────────

# Heading / caption anchors that mark the redemption-code section of
# the Wikiru page. We only consume tables that appear AFTER one of
# these anchors, which keeps navigation tables and history-event
# tables out of the parser's view.
_ANCHOR_RE = re.compile(
    r"(交換コード|コード一覧|コード表|コードリスト|引き換えコード|特典コード)",
)

# Strong code signal: uppercase ASCII letters + digits + dots + dashes.
# 4–30 chars. R1999 codes are 4–20; allow 30 for safety margin.
_CODE_ALNUM_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-_]{3,29}$")

# Anything that contains Japanese kana, kanji, or CJK punct.
_HAS_CJK_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff\u4e00-\u9fff]")

# Single-line expiry: '5/25', '12/3', '2026/5/25', '2026-05-25'
_DATE_SLASH_MD_RE = re.compile(r"^(\d{1,2})/(\d{1,2})$")
_DATE_SLASH_YMD_RE = re.compile(r"^(\d{4})/(\d{1,2})/(\d{1,2})$")
_DATE_DASH_YMD_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_DATE_RANGE_RE = re.compile(
    r"^\s*(\d{1,2})/(\d{1,2})\s*[~\-～]\s*(\d{1,2})/(\d{1,2})\s*$"
)

# Sentinels meaning "no expiry": '-', '--', '---', '―', 'なし', '無期限'
_NO_EXPIRY_RE = re.compile(r"^[-—–―]{1,3}$|^(なし|無し|無期限|期限なし|未定)$")

# Separator characters used to split a single-cell ``code — reward``
# string. Matches the Step 5 prompt's separator semantic rule.
_SEPARATOR_RE = re.compile(r"\s*[—–\-:：]\s*")

# Header labels that identify the reward / expiry columns. Matched
# case-insensitively against ``<th>`` text (whitespace stripped).
#
# t_5b4fa702 — the live page uses ``交換内容`` for the reward column
# and ``有効期間`` for the expiry column. Both are now in the token
# sets so the parser locks onto the real redemption-code table
# (``コード / 有効期間 / 交換内容 / 備考``) and skips version /
# event / wrapper tables that share the ``style_table`` class.
_REWARD_HEADER_TOKENS = (
    "交換内容", "報酬内容", "特典", "内容", "リワード", "reward", "description",
)
_EXPIRY_HEADER_TOKENS = (
    "有効期間", "有効期限", "交換期限", "使用期限", "終了日", "expiry", "expires", "until",
)

# Blocklist of short CJK strings that look like JP codes on the surface
# but are common wiki-UI / navigation words. We match these as whole
# words (no substring matches) to avoid masking real codes like
# ``2.5アニバーサリー記念``.
_NON_CODE_CJK: frozenset[str] = frozenset({
    "コメント", "コメント欄", "コメントする", "編集", "編集する",
    "履歴", "検索", "ログイン", "ログアウト", "新規作成",
    "トップ", "メニュー", "ホーム", "こちら", "ここ",
    "目次", "概要", "関連項目", "関連ページ", "外部リンク",
    "注意", "注記", "脚注", "出典", "参考文献",
    "最終更新", "投稿者", "カテゴリ", "タグ",
    "コード", "コード一覧", "コード表",
})


# ── Helpers ────────────────────────────────────────────────────────────────

def _classify_expiry(text: str) -> tuple[str, str]:
    """Classify a single expiry-hint cell into ``(hint, format)``.

    Returns ``("", "unknown")`` for blank input. Returns the raw cell
    text plus a format tag so the caller can decide whether to keep
    the raw hint (for storage) or run it through
    ``storage.db.parse_expiry_hint`` to compute the publishable
    ``expiry_parsed`` timestamp.
    """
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
    # Free-text hint (e.g. "2026年5月25日まで") — keep raw, mark unknown
    return s, "unknown"


def _is_jp_code(text: str) -> bool:
    """True iff ``text`` looks like a valid JP redeem code.

    A JP code is:
      * ASCII alphanumeric (handled by ``_CODE_ALNUM_RE`` separately), OR
      * A short string (≤ 30 chars) containing Japanese kana/kanji and
        no whitespace. We intentionally exclude CJK punctuation that
        looks like prose (``。`` / ``、`` / ``「」``).

    Wiki UI / navigation words (``コメント``, ``編集``, ``コード一覧``
    …) are also excluded via ``_NON_CODE_CJK`` so a navigation row
    in the same table does not get treated as a code row.
    """
    if not text:
        return False
    if any(ch.isspace() for ch in text):
        return False
    if len(text) > 30:
        return False
    if not _HAS_CJK_RE.search(text):
        return False
    # Reject pure punctuation / decorative chars
    if all(_HAS_CJK_RE.match(ch) is None for ch in text):
        return False
    # Whole-word blocklist for common wiki UI / navigation words.
    if text in _NON_CODE_CJK:
        return False
    return True


def _split_code_and_reward(cell_text: str) -> tuple[str, str]:
    """Split a single-cell ``code — reward`` value into two parts.

    Returns ``(code, "")`` when no separator is found.
    """
    s = (cell_text or "").strip()
    if not s:
        return "", ""
    parts = _SEPARATOR_RE.split(s, maxsplit=1)
    if len(parts) < 2:
        return s, ""
    return parts[0].strip(), parts[1].strip()


def _find_anchor_element(soup: BeautifulSoup):
    """Return the first code-section anchor element in document order.

    The anchor is the heading / caption / short paragraph that names
    the redemption-code section (one of the ``_ANCHOR_RE`` patterns:
    ``交換コード`` / ``コード一覧`` / ``コード表`` / ``引き換えコード`` /
    ``特典コード``).

    Returns ``None`` when no anchor is found — in that case the caller
    falls back to "consider every table in the document", with the
    table-header filter (``_is_code_table``) preventing the wrapper /
    layout / menu / event tables from being mis-parsed.

    t_5b4fa702 — the live page's ``<h1>交換コード</h1>`` is buried
    several divs deep, so the old "direct body child" index lookup
    returned the wrong sibling. Searching the full document tree in
    BeautifulSoup's natural document order makes the anchor match
    the position the real code table appears in, and gives the
    ``table-after-anchor`` filter a stable invariant.
    """
    # 1. Headings — most common in the live page.
    for heading in soup.find_all(["h1", "h2", "h3", "h4"]):
        text = heading.get_text(strip=True)
        if _ANCHOR_RE.search(text):
            return heading
    # 2. Table captions — used by some wiki skins.
    for caption in soup.find_all("caption"):
        text = caption.get_text(strip=True)
        if _ANCHOR_RE.search(text):
            return caption
    # 3. Short <p> / <div> / <span> with anchor text near the top.
    for el in soup.find_all(["p", "div", "span"]):
        text = el.get_text(strip=True)
        if not text or len(text) > 60:
            continue
        if _ANCHOR_RE.search(text):
            return el
    return None


def _is_after(anchor, candidate) -> bool:
    """True iff ``candidate`` appears strictly after ``anchor`` in
    document order.

    Both arguments are BeautifulSoup ``Tag`` instances (or ``None``).
    Returns ``True`` when the order cannot be determined — that
    fallback is safe because the table-header filter
    (``_is_code_table``) is the real gate, not the anchor check.
    """
    if anchor is None or candidate is None:
        return True
    if anchor is candidate:
        return False
    if candidate in anchor.descendants:
        # ``candidate`` is a descendant of ``anchor`` (e.g. a heading
        # that contains a table). Treat as "after" so the table is
        # still considered.
        return True
    # Walk up to the common root and compare sibling-order positions.
    anchor_root = anchor.find_parent()
    candidate_root = candidate.find_parent()
    if anchor_root is None or candidate_root is None:
        return True
    if anchor_root is candidate_root:
        # Same parent: compare positions in parent.children.
        try:
            anchor_idx = list(anchor_root.children).index(anchor)
            candidate_idx = list(anchor_root.children).index(candidate)
            return candidate_idx > anchor_idx
        except ValueError:
            return True
    # Different parents: anchor's root is candidate's root or a strict
    # ancestor of it. Walk up to the shared root, then compare its
    # children.
    shared = None
    for ancestor in anchor_root.parents:
        if candidate_root in ancestor.descendants or candidate_root is ancestor:
            shared = ancestor
            break
    if shared is None:
        return True
    try:
        return shared.descendants.index(candidate) > shared.descendants.index(anchor)
    except (ValueError, AttributeError):
        return True


def _has_immediate_th(table: Tag) -> bool:
    """True iff ``table`` has any ``<th>`` that belongs to a row of
    this table (i.e. a real header cell, not a ``<th>`` deep inside
    a nested table's subtree).

    The live page's real code tables put their ``<th>`` cells inside
    a ``<thead><tr><th>...`` structure; the wrapper layout table has
    no direct ``<th>``, only nested tables that transitively contain
    ``<th>`` cells. Distinguishing the two is what makes
    ``_is_code_table`` reject the wrapper.
    """
    for th in table.find_all("th"):
        # Walk up to the nearest enclosing <table>. If that table is
        # ``table`` itself, the <th> is one of OUR header cells.
        parent = th.parent
        while parent is not None and parent is not table:
            if parent.name == "table":
                # <th> belongs to a nested table, not us.
                break
            parent = parent.parent
        if parent is table:
            return True
    return False


def _header_text_list(table: Tag) -> list[str]:
    """Return the lower-cased header-cell text of ``table`` in column
    order. Returns ``[]`` when the table has no ``<thead>`` / ``<th>``
    row of its own (i.e. it's a wrapper table whose ``<th>`` cells
    all live inside nested tables).
    """
    head_row = None
    thead = table.find("thead")
    if thead is not None:
        # The header row must belong to THIS table, not a nested one.
        for tr in thead.find_all("tr"):
            # Walk up to the nearest enclosing <table>.
            parent = tr.parent
            while parent is not None and parent is not table:
                if parent.name == "table":
                    break
                parent = parent.parent
            if parent is table:
                head_row = tr
                break
    if head_row is None:
        for tr in table.find_all("tr"):
            # Same "this table, not a nested one" check.
            parent = tr.parent
            while parent is not None and parent is not table:
                if parent.name == "table":
                    break
                parent = parent.parent
            if parent is table and tr.find("th"):
                head_row = tr
                break
    if head_row is None:
        return []
    return [
        cell.get_text(strip=True).lower()
        for cell in head_row.find_all(["th", "td"])
    ]


def _is_code_table(table: Tag) -> bool:
    """True iff ``table`` is a redemption-code table (not a wrapper /
    menu / event / version / comment table).

    Heuristic — a table is treated as a code table when:

      1. It has at least one direct ``<th>`` cell (filters out the
         big wrapper layout table and one-cell comment / nav tables).
      2. Its header row text contains the code marker (``コード`` or
         ``code``) AND a reward marker (one of
         ``_REWARD_HEADER_TOKENS``). The code marker is required so
         ``バージョン名 / 開催期間`` / ``イベント名 / 開催期間`` tables
         are not mistaken for code tables even when they share the
         ``style_table`` class.

    The expiry header is optional — a code table that uses the
    `コード / 交換内容 / 備考` shape (no expiry column at all) is
    still picked up. The parser's row-level expiry parsing is a
    no-op when the table has no expiry column.
    """
    if not _has_immediate_th(table):
        return False
    headers = _header_text_list(table)
    if not headers:
        return False
    has_code_marker = any(("コード" in h) or ("code" in h) for h in headers)
    has_reward_marker = any(
        any(token in h for token in _REWARD_HEADER_TOKENS)
        for h in headers
    )
    return has_code_marker and has_reward_marker


def _header_label_map(table: Tag) -> dict[str, int]:
    """Map header-cell text to its column index in ``table``.

    Returns ``{}`` when the table has no ``<thead>`` / ``<th>`` row.
    Empty ``{}`` means the caller must fall back to positional logic.
    """
    mapping: dict[str, int] = {}
    head_row = table.find("thead")
    if head_row is not None:
        row = head_row.find("tr")
    else:
        # Take the first row that contains <th> cells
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
        for token in _REWARD_HEADER_TOKENS:
            if token in text:
                mapping["reward"] = idx
                break
        for token in _EXPIRY_HEADER_TOKENS:
            if token in text:
                mapping["expiry"] = idx
                break
        if "コード" in text or "code" in text:
            mapping["code"] = idx
    return mapping


# ── Public API ─────────────────────────────────────────────────────────────

def parse_wikiru_page(html: str, source_url: str = "") -> list[dict]:
    """Parse a Wikiru JP page into redemption-code rows.

    Args:
        html: Raw HTML body of the Wikiru redemption-code page.
        source_url: The canonical page URL, stored verbatim on every
            emitted row for traceability / publish_attempts linking.

    Returns:
        List of dicts shaped per the module docstring. Empty list when
        no anchor / no matching table / no candidate rows are found —
        the caller is expected to LLM-fallback in that case.

    t_5b4fa702 — the previous implementation iterated over body
    children and accepted every table after the anchor, which let
    the live page's outer layout / wrapper table (the huge
    ``<table>`` that contains the version / event / code tables as
    nested children) feed its own non-code rows into the candidate
    set. The current implementation narrows the candidate set with
    two filters that work together:

      1. ``_is_code_table`` — accept only tables that have a direct
         ``<th>`` row containing both a code marker (``コード`` /
         ``code``) and a reward marker (``交換内容`` / ``報酬内容``
         / etc.). The big wrapper table has no direct ``<th>`` and
         is rejected; the version / event tables have a
         ``<th>`` but no code marker and are rejected; only the
         real redemption-code tables pass.
      2. The anchor check — only tables that appear after the
         ``<h1>交換コード</h1>`` (or equivalent heading / caption /
         short paragraph) are considered. The anchor is searched
         anywhere in the document tree, not just as a direct body
         child (the live page's ``<h1>`` is several divs deep).
    """
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    anchor = _find_anchor_element(soup)

    # Iterate every <table> in document order; the two filters below
    # narrow the candidate set down to the real redemption-code
    # tables.
    rows: list[dict] = []
    seen_codes: set[str] = set()
    for table in soup.find_all("table"):
        if anchor is not None and not _is_after(anchor, table):
            continue
        if not _is_code_table(table):
            continue
        header_map = _header_label_map(table)
        for tr in table.find_all("tr"):
            cells = tr.find_all(["td", "th"])
            if not cells:
                continue
            # Skip header rows that ONLY contain <th> cells
            if all(c.name == "th" for c in cells):
                continue
            row = _extract_row(cells, header_map, source_url)
            if row is None:
                continue
            if row["code"] in seen_codes:
                continue
            seen_codes.add(row["code"])
            rows.append(row)

    return rows


def _extract_row(
    cells: list,
    header_map: dict[str, int],
    source_url: str,
) -> Optional[dict]:
    """Convert one ``<tr>`` cell list into a redemption-code dict, or None."""
    # Resolve code cell. Prefer the explicit header index; otherwise
    # take the first cell.
    code_idx = header_map.get("code", 0)
    if code_idx >= len(cells):
        code_idx = 0
    code_cell = cells[code_idx].get_text(separator=" ", strip=True)
    code, inline_reward = _split_code_and_reward(code_cell)
    if not code:
        return None
    # Validate the candidate. ASCII alnum first (most common case), then
    # JP code shape, then drop the row.
    if not (_CODE_ALNUM_RE.match(code) or _is_jp_code(code)):
        return None

    # Reward column
    reward_idx = header_map.get("reward")
    if reward_idx is not None and reward_idx < len(cells):
        reward_text = cells[reward_idx].get_text(separator=" ", strip=True)
    else:
        reward_text = ""
    # Inline reward from the code cell takes precedence when the
    # reward column is empty.
    reward_description = (reward_text or inline_reward).strip()

    # Expiry column
    expiry_idx = header_map.get("expiry")
    expiry_text = ""
    if expiry_idx is not None and expiry_idx < len(cells):
        expiry_text = cells[expiry_idx].get_text(separator=" ", strip=True)
    expiry_hint, expiry_format = _classify_expiry(expiry_text)

    return {
        "code": code,
        "server": "JP",
        "reward_description": reward_description,
        "expiry_hint": expiry_hint,
        "expiry_format": expiry_format,
        "source_url": source_url,
    }


def to_extraction_results(rows: list[dict], post: dict) -> list[dict]:
    """Convert parser rows into the LLM-style extraction shape.

    The shape matches the per-post entry expected by main.py's Step 5
    path:

        {
          "post_id": <str>,
          "has_code": True,
          "codes_found": [<str>, ...],
          "server": "JP",
          "reward_description": <str>,
          "expiry_hint": <str>,
          "code_in_image": False,
          "confidence": 1.0,         # deterministic parser → 1.0
          "source_url": <str>,
        }

    Per-pair emit: one extraction result per (code, expiry) pair, so
    each row's expiry_hint stays aligned with its single code. The
    collector's ``post_id`` / ``source_url`` are taken from the input
    ``post`` dict (the calling collector must populate them on every
    Wikiru synthetic post — see ``collectors.wikiru_collector``).
    """
    if not rows:
        return []
    post_id = str(post.get("id", ""))
    fallback_url = str(post.get("url", ""))
    out: list[dict] = []
    for row in rows:
        out.append({
            "post_id": post_id,
            "has_code": True,
            "codes_found": [row["code"]],
            "server": "JP",
            "reward_description": row.get("reward_description", "") or "",
            "expiry_hint": row.get("expiry_hint", "") or "",
            "code_in_image": False,
            "confidence": 1.0,
            "source_url": row.get("source_url") or fallback_url,
        })
    return out


__all__ = [
    "parse_wikiru_page",
    "to_extraction_results",
]
