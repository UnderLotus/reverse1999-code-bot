"""
R1999 Code Bot v2 — Deterministic Facebook TW post parser.

The live TW Facebook posts fetched via FetchRSS embed redeem-code
information as two HTML-encoded anchor lines:

  * ``請收下補給福利：<CODE>``
  * ``兌換截止期限：YYYY/M/D HH:MM``

(FetchRSS serialises those characters as numeric character references
in the XML payload, so we match both the raw CJK strings AND their
``&#xNNNN;`` HTML-escaped forms — see the live post
``https://www.facebook.com/212886231807256/posts/979177895178082``.)
The parser anchors on the redeem-code line and binds it to the closest
following expiry line. When the redeem-code anchor is present but the
expiry anchor is missing, the parser flags the row with
``llm_required=True`` so the caller routes it through the existing LLM
fallback path instead of emitting a partial extraction.

Output shape
------------
A list of dicts:

    {
      "code": <str>,
      "server": "TW",
      "reward_description": <str>,        # post body excerpt around the anchor
      "expiry_hint": <str> | None,        # "YYYY/M/D HH:MM" or None when missing
      "source_url": <str>,
      "status": "active",
      "llm_required": bool,                # True iff expiry anchor was missing
    }
"""

from __future__ import annotations

import html as html_lib
import logging
import re
from typing import Optional

logger = logging.getLogger(__name__)


# ── Regex catalogue ────────────────────────────────────────────────────────

# Redeem-code anchor phrases. We accept the verbatim Chinese phrase
# (after HTML-entity decoding) AND its numeric character reference
# form, because FetchRSS may render either depending on how the
# upstream post was generated.
#
# The code value itself is captured by ``([A-Z0-9][A-Za-z0-9]{3,29})``
# (uppercase first char so it never accidentally picks up Chinese
# punctuation or HTML tags). 4–30 chars matches the typical R1999
# code length on TW.
_REDEEM_ANCHOR_RE = re.compile(
    r"(?:"
    r"(?:請|请)收下(?:補給|补給|補|补)給?福利\s*[:：]\s*"
    r"|&#x8acb;&#x6536;&#x4e0b;&#x88dc;&#x7d66;&#x798f;&#x5229;&#xff1a;"
    r"|&#x8bf7;&#x6536;&#x4e0b;&#x8865;&#x7ed9;&#x798f;&#x5229;&#xff1a;"
    r")\s*"
    r"([A-Z0-9][A-Za-z0-9]{3,29})",
    re.UNICODE,
)

# Expiry anchor phrase. We accept both 截止期限 (typical) and 截止時間
# (variant) plus their NCR-escaped forms.
_EXPIRY_ANCHOR_RE = re.compile(
    r"(?:"
    r"(?:兌換|兑换)截止(?:期限|時間|时间)\s*[:：]\s*"
    r"|&#x514c;&#x63db;&#x622a;&#x6b62;&#x671f;&#x9650;&#xff1a;"
    r"|&#x5151;&#x6362;&#x622a;&#x6b62;&#x671f;&#x9650;&#xff1a;"
    r"|&#x514c;&#x63db;&#x622a;&#x6b62;&#x6642;&#x9593;&#xff1a;"
    r")\s*"
    r"(\d{4}/\d{1,2}/\d{1,2}(?:\s+\d{1,2}:\d{2})?)",
    re.UNICODE,
)

# Strong code signal: matches the existing Bahamut / Fandom predicates.
_CODE_ALNUM_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\\-_]{3,29}$")


def _is_tw_code(text: str) -> bool:
    """True iff ``text`` looks like a valid TW redeem code.

    TW codes on the official Facebook posts are uppercase ASCII
    alphanumeric. Mixed case is rare but accepted as a fallback for
    any future variant.
    """
    if not text:
        return False
    if any(ch.isspace() for ch in text):
        return False
    if len(text) > 30:
        return False
    candidate = text.strip()
    if _CODE_ALNUM_RE.match(candidate):
        return True
    if re.match(r"^[A-Za-z0-9][A-Za-z0-9.\-_]{3,29}$", candidate):
        return True
    return False


def _strip_html_for_text_search(html_text: str) -> str:
    """Reduce HTML to a flat text suitable for anchor matching.

    FetchRSS wraps the post body in HTML; we don't want the parser to
    care about the markup — just find the anchor lines. We strip
    ``<br>``/``</p>``/``</div>`` to newlines (so line-bounded anchors
    still work), drop the rest of the tags, and HTML-entity-decode so
    ``&#x8acb;...&#x798f;&#x5229;&#xff1a;UP9VYKDG`` becomes the raw
    CJK phrase ``請收下補給福利：UP9VYKDG`` for downstream matching.
    """
    text = html_text or ""
    # Treat common block / break tags as line boundaries.
    text = re.sub(
        r"</?(?:br|p|div|li|ul|ol|h[1-6])[^>]*>",
        "\n",
        text,
        flags=re.IGNORECASE,
    )
    # Strip the remaining tags.
    text = re.sub(r"<[^>]+>", "", text)
    # Decode HTML entities (numeric character refs + named refs).
    text = html_lib.unescape(text)
    return text


def parse_facebook_post(html: str, source_url: str = "") -> list[dict]:
    """Parse a Facebook FetchRSS XML body into redeem-code rows.

    The function is intentionally tolerant: it works on either the raw
    FetchRSS XML (which encodes CJK as ``&#xNNNN;``) or a plain HTML /
    plain-text post body (which already has the raw CJK characters).
    Both forms are normalised through ``_strip_html_for_text_search``
    before anchor matching.

    Returns an empty list when no redeem-code anchor is found — the
    caller (Step 5 / resume Layer 2) treats that as "fall back to LLM
    or pass through", matching the existing post-filter behaviour.

    A redeem-code anchor WITHOUT an expiry anchor returns the row with
    ``llm_required=True`` so the caller knows the deterministic
    extraction is incomplete.
    """
    if not html:
        return []
    text = _strip_html_for_text_search(html)
    if not text.strip():
        return []

    code_matches = list(_REDEEM_ANCHOR_RE.finditer(text))
    if not code_matches:
        return []

    expiry_matches = list(_EXPIRY_ANCHOR_RE.finditer(text))

    rows: list[dict] = []
    seen_codes: set[str] = set()
    for cm in code_matches:
        code = cm.group(1)
        if not _is_tw_code(code):
            continue
        if code in seen_codes:
            continue
        seen_codes.add(code)

        # Bind the expiry: prefer the next expiry anchor after the
        # code match (matches the live UP9VYKDG post pattern: code
        # line followed by expiry line). If none exists, fall back to
        # the previous expiry anchor (in case the post order is
        # different).
        expiry_hint: Optional[str] = None
        llm_required = True
        for em in expiry_matches:
            if em.start() >= cm.end():
                expiry_hint = em.group(1)
                llm_required = False
                break
        if expiry_hint is None and expiry_matches:
            # No expiry anchor follows this code; try the most-recent
            # preceding one. Mark as llm_required to be conservative.
            preceding = [em for em in expiry_matches if em.end() <= cm.end()]
            if preceding:
                expiry_hint = preceding[-1].group(1)
                # We found a preceding expiry, but it might not belong
                # to THIS code (could belong to a previous code in a
                # multi-code post). Be conservative: still mark
                # llm_required so the LLM confirms the pairing.
                llm_required = True

        # Reward description = the line containing the code anchor
        # (minus the anchor phrase). Fall back to the surrounding
        # text when the anchor isn't on its own line.
        line_start = text.rfind("\n", 0, cm.start()) + 1
        line_end = text.find("\n", cm.end())
        if line_end == -1:
            line_end = len(text)
        reward_line = text[line_start:line_end].strip()
        # Strip the anchor prefix from the reward line so the
        # extracted text starts at "福利..." or similar content.
        reward_clean = re.sub(
            r"^(?:請|请)收下(?:補給|补給|補|补)給?福利\s*[:：]\s*",
            "",
            reward_line,
        ).strip()
        if not reward_clean:
            reward_clean = reward_line

        rows.append({
            "code": code,
            "server": "TW",
            "reward_description": reward_clean,
            "expiry_hint": expiry_hint,
            "source_url": source_url,
            "status": "active",
            "llm_required": llm_required,
        })
    return rows


def to_extraction_results(
    rows: list[dict],
    post: dict,
) -> list[dict]:
    """Convert parser rows into the LLM-style extraction shape.

    Output shape mirrors ``collectors.fandom_parser.to_extraction_results``
    so ``main.py`` can treat Facebook rows the same way it treats the
    other sources. The ``llm_required`` flag propagates verbatim so the
    caller can decide whether to send the row through LLM.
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
            "server": "TW",
            "reward_description": row.get("reward_description", "") or "",
            "expiry_hint": row.get("expiry_hint", "") or "",
            "code_in_image": False,
            "confidence": 1.0,
            "source_url": row.get("source_url") or fallback_url,
            "llm_required": bool(row.get("llm_required", False)),
        })
    return out


__all__ = [
    "parse_facebook_post",
    "to_extraction_results",
]
