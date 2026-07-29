"""
R1999 Code Bot v2 — Deterministic Pocket Tactics ``Reverse: 1999 codes``
parser.

The live Pocket Tactics page at
``https://www.pockettactics.com/reverse-1999/codes`` structures the
active code list as a single ``<ul>`` immediately following the anchor
sentence ``Here are all of the new Reverse: 1999 codes:``. Each list
item is ``<li><strong>CODE</strong> - reward (new!)</li>``. The expired
codes live in a SEPARATE ``<ul>`` further down the page (introduced by
``Expired codes:``).

Per ``t_e99d6284`` body:

  * Parse only the **active** list immediately following the anchor.
    The expired section MUST NEVER enter extraction.
  * Capture page-wide freshness evidence (``article:modified_time``)
    so the collector's checkpoint can refuse to advance on a stale /
    truncated snapshot.
  * Reject empty / truncated structural drift — return ``[]`` instead of
    a partial row set when the anchor is missing or the list is
    malformed. A partial emit would silently bypass the LLM fallback
    and ship stale data to the publish queue.
  * Preserve source URL on every row so the formatter can attribute the
    code to Pocket Tactics in the public ``Sources:`` footer.

Output shape
------------
A list of dicts:

    {
      "code": <str>,
      "server": "GL",
      "reward_description": <str>,
      "expiry_hint": <str>,          # always "" — PT page has no per-code expiry
      "source_url": <str>,
      "status": "active",
    }

Expiry is intentionally left empty: Pocket Tactics does not publish
per-code expiry dates. The page-wide ``article:modified_time`` is the
only freshness signal we get, and it's surfaced separately via
``extract_page_metadata``.
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Optional

from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)


# ── Regex catalogue ────────────────────────────────────────────────────────

# Anchor phrase that introduces the active list. Case-insensitive
# substring match; the live page uses the trailing colon consistently.
_ACTIVE_ANCHOR_RE = re.compile(
    r"Here are all of the new Reverse: 1999 codes\s*:?",
    re.IGNORECASE,
)

# Anchor phrase for the expired list. We never read past it; the
# parser stops the active-list extraction BEFORE this point and never
# emits anything from the expired ``<ul>``.
_EXPIRED_ANCHOR_RE = re.compile(
    r"Expired codes\s*:?",
    re.IGNORECASE,
)

# Strong code signal: uppercase ASCII letters + digits + dots + dashes.
# Matches the same shape the LLM extraction path accepts.
_CODE_ALNUM_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-_]{3,29}$")
# Per-line prefix inside ``<li>`` is ``<strong>CODE</strong>``. The
# pattern below extracts the contents of the first ``<strong>`` tag in
# a list item.
_FIRST_STRONG_RE = re.compile(
    r"<strong>\s*([A-Za-z0-9][A-Za-z0-9._\-]{3,29})\s*</strong>",
)

# Stop conditions for the active-list window. After the anchor we read
# until ANY of these:
#   * the closing ``</ul>`` of the active list (normal path),
#   * the next ``<h2>`` (page re-org put another section between us
#     and the active list — drift signal),
#   * the expired-codes anchor (drift signal — page merged the two
#     lists into one paragraph),
#   * end-of-document (truncation drift).
_WINDOW_STOP_RE = re.compile(
    r"</ul>|<h2>|Expired codes\s*:?",
    re.IGNORECASE,
)


# ── Helpers ────────────────────────────────────────────────────────────────


def _is_gl_code(text: str) -> bool:
    """True iff ``text`` looks like a valid GL redeem code.

    Same shape as the fandom_parser predicate, but also accepts
    MixedCase (e.g. ``AtomicHeartCollab0723``, ``OpenSesame``). Pocket
    Tactics uses both uppercase and mixed-case codes.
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
    # Mixed case: same charset, but the first char may be lowercase too.
    if re.match(r"^[A-Za-z0-9][A-Za-z0-9.\-_]{3,29}$", candidate):
        return True
    return False


_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def _strip_html_comments(html: str) -> str:
    """Remove ``<!-- ... -->`` comments so a truncated comment that
    happens to mention ``</ul>`` doesn't fool the window-stop detector.
    """
    return _HTML_COMMENT_RE.sub("", html or "")


def _extract_window(html: str) -> tuple[str, str]:
    """Return ``(window_html, drift_reason)``.

    ``window_html`` is the HTML between the active anchor and the first
    stop condition. ``drift_reason`` is an empty string on a clean
    window, or one of ``"missing_anchor"`` / ``"truncated_no_close"``
    / ``"drift_stop_<X>"`` describing why the window is unreliable.
    """
    clean = _strip_html_comments(html)
    m = _ACTIVE_ANCHOR_RE.search(clean)
    if not m:
        return "", "missing_anchor"
    body = clean[m.end():]
    stop = _WINDOW_STOP_RE.search(body)
    if not stop:
        # We hit end-of-document without a closing tag — truncated.
        return "", "truncated_no_close"
    snippet = body[: stop.start()]
    drift = ""
    if stop.group(0).lower().startswith("</ul>"):
        # Normal path. snippet is the inside of the active <ul>.
        drift = ""
    elif stop.group(0).lower().startswith("<h2"):
        drift = "drift_h2_before_list"
    else:
        drift = "drift_expired_anchor_before_list"
    return snippet, drift


# ── Public API ──────────────────────────────────────────────────────────────


def canonical_active_codes_sha256(rows: list[dict]) -> str:
    """Return the canonical SHA-256 hex of the active-code payload.

    The canonical identity is computed deterministically over the
    sorted ``(code, server)`` pairs with stable separators so two
    invocations of the deterministic parser on the same active
    list produce the same hash regardless of source-order or
    parser-call order. This is the semantic identity the
    ``PocketTacticsCollector`` stores in the checkpoint under
    ``last_seen_active_codes_sha256`` — separated from the raw
    HTML body sha so a dynamic-only mutation (ad injection, share
    bar, comment region, randomised epoch) does NOT change the
    semantic identity and the collector can stay quiet.

    Compatibility:
      * ``code`` is whitespace-trimmed + case-folded (R1999
        codes are documented uppercase; live-collector case
        variants are normalised by the existing same-cycle
        reconciliation layer).
      * ``server`` is whitespace-trimmed + uppercased.
      * Empty rows are skipped (whitespace-only code, missing
        server, etc.) so the identity is stable across a page
        that accidentally renders an empty ``<li>``.

    Args:
        rows: deterministic-parser output (the same shape
            ``parse_pockettactics_page`` returns). An empty list
            returns the SHA-256 of the empty string — a stable
            sentinel so the collector can distinguish "no active
            codes" from "no checkpoint yet".
    """
    materialised = sorted(
        (
            (str(r.get("code") or "").strip().upper(),
             str(r.get("server") or "").strip().upper())
            for r in rows
        )
    )
    materialised = [(c, s) for c, s in materialised if c and s]
    joined = "\n".join(f"{c}|{s}" for c, s in materialised)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def parse_pockettactics_page(html: str, source_url: str = "") -> list[dict]:
    """Parse the active Pocket Tactics code list into rows.

    Returns an empty list when the anchor is missing OR the active list
    is structurally drifted (no closing ``</ul>``, expired anchor before
    the closing tag, or ``<h2>`` interrupting the window). The caller
    is expected to refuse the parse and either fall back to LLM or
    refuse to advance the checkpoint.

    Empty / non-string input also returns ``[]``.
    """
    if not html:
        return []
    snippet, drift = _extract_window(html)
    if drift:
        logger.warning(
            "Pocket Tactics parser window rejected: %s (source_url=%r)",
            drift, source_url,
        )
        return []
    if "<ul>" not in snippet and "</li>" not in snippet:
        # Anchor present but no list at all — drift, refuse to emit.
        logger.warning(
            "Pocket Tactics parser: anchor found but no <ul>/</li> "
            "in window (source_url=%r)",
            source_url,
        )
        return []

    soup = BeautifulSoup(snippet, "html.parser")
    rows: list[dict] = []
    seen: set[str] = set()
    for li in soup.find_all("li"):
        # The first <strong> is the code. Fall back to a regex on the
        # raw HTML in case BeautifulSoup mis-tokenised the strong tag
        # (the live page uses no whitespace inside <strong>CODE</strong>).
        strong = li.find("strong")
        code = ""
        if strong is not None and strong.get_text(strip=True):
            code = strong.get_text(strip=True)
        else:
            lm = _FIRST_STRONG_RE.search(str(li))
            if lm:
                code = lm.group(1)
        if not code or not _is_gl_code(code):
            continue
        if code in seen:
            continue
        seen.add(code)
        # Reward description = the list item's text with the leading
        # "CODE -" / "CODE –" prefix stripped. This matches what the
        # LLM extraction path produces: just the human-readable reward.
        li_text = li.get_text(separator=" ", strip=True)
        reward = re.sub(
            rf"^\s*{re.escape(code)}\s*[-–—:]\s*",
            "",
            li_text,
        ).strip()
        if not reward:
            # Fallback to the raw text when the prefix strip leaves an
            # empty string (e.g. ``<li><strong>CODE</strong></li>`` with
            # no reward text — shouldn't happen on the live page, but be
            # defensive).
            reward = li_text
        rows.append({
            "code": code,
            "server": "GL",
            "reward_description": reward,
            "expiry_hint": "",
            "source_url": source_url,
            "status": "active",
        })
    return rows


def extract_page_metadata(html: str) -> dict:
    """Extract page-wide freshness / evidence metadata.

    Currently surfaces:

      * ``article_modified_time``: ISO 8601 string from the
        ``<meta property="article:modified_time" content="...">`` tag,
        or ``None`` when missing. This is the only freshness anchor the
        Pocket Tactics page exposes; the collector compares it against
        the checkpoint's recorded value to decide whether to advance.

      * ``anchor_found``: ``True`` when the active-list anchor phrase is
        present in the page. ``False`` means structural drift (anchor
        removed / page replaced with a different layout).

    Args:
        html: raw page HTML.

    Returns:
        ``{"article_modified_time": str | None, "anchor_found": bool}``.
    """
    if not html:
        return {"article_modified_time": None, "anchor_found": False}
    m = re.search(
        r'<meta[^>]+property="article:modified_time"[^>]+content="([^"]+)"',
        html,
        re.IGNORECASE,
    )
    article_modified_time = m.group(1) if m else None
    anchor_found = bool(_ACTIVE_ANCHOR_RE.search(html))
    return {
        "article_modified_time": article_modified_time,
        "anchor_found": anchor_found,
    }


def to_extraction_results(
    rows: list[dict],
    post: dict,
) -> list[dict]:
    """Convert parser rows into the LLM-style extraction shape.

    Output shape mirrors ``collectors.fandom_parser.to_extraction_results``
    so ``main.py`` can treat Pocket Tactics rows the same way it treats
    Fandom rows downstream.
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
            "server": "GL",
            "reward_description": row.get("reward_description", "") or "",
            "expiry_hint": row.get("expiry_hint", "") or "",
            "code_in_image": False,
            "confidence": 1.0,
            "source_url": row.get("source_url") or fallback_url,
        })
    return out


__all__ = [
    "parse_pockettactics_page",
    "extract_page_metadata",
    "to_extraction_results",
    "canonical_active_codes_sha256",
]
