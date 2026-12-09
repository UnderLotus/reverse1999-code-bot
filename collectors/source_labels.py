"""
R1999 Code Bot v2 — Source short-label vocabulary.

Translates a row's ``(platform, account, url, server)`` into the closed set of
short labels displayed in the Bluesky ``Sources:`` footer.

Vocabulary (closed set)
-----------------------
* ``Bahamut``     — Bahamut community aggregation thread (TW / JP / GL)
* ``GL-Reddit``   — Reddit GL Atom RSS (r/Reverse1999Codes / r/Reverse1999)
* ``JP-Wikiru``   — Wikiru JP redemption-code page
* ``TW-Facebook`` — Official TW Facebook page via FetchRSS
"""

from __future__ import annotations

import re

ALLOWED_SHORT_LABELS: tuple[str, ...] = (
    "Bahamut",
    "GL-Reddit",
    "JP-Wikiru",
    "TW-Facebook",
)

_LOOKUP_BY_PLATFORM: dict[str, str] = {
    "bahamut": "Bahamut",
    "reddit_gl": "GL-Reddit",
    "wikiru_jp": "JP-Wikiru",
    "facebook": "TW-Facebook",
}

_LOOKUP_BY_PLATFORM_ACCOUNT: dict[tuple[str, str], str] = {
    ("facebook", "REVERSE1999_TW_FACEBOOK"): "TW-Facebook",
    ("facebook", "@REVERSE1999_TW"): "TW-Facebook",
    ("bahamut", "兌換碼集中串"): "Bahamut",
    ("wikiru_jp", "WIKIRU_JP"): "JP-Wikiru",
    ("reddit_gl", "REDDIT_GL"): "GL-Reddit",
}

_LOOKUP_BY_URL_FRAGMENT: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"forum\.gamer\.com\.tw", re.IGNORECASE), "Bahamut"),
    (re.compile(r"reverse1999\.wikiru\.jp", re.IGNORECASE), "JP-Wikiru"),
    (re.compile(r"reddit\.com/r/reverse1999", re.IGNORECASE), "GL-Reddit"),
    (re.compile(r"arctic-shift\.photon-reddit\.com", re.IGNORECASE), "GL-Reddit"),
    (re.compile(r"facebook\.com/Reverse1999", re.IGNORECASE), "TW-Facebook"),
)


def short_label_for(
    platform: str,
    account: str = "",
    url: str = "",
    server: str = "",
) -> str | None:
    """Resolve the closed-vocabulary short label for a source row.

    Returns ``None`` when the source cannot be mapped (fail closed — never
    fabricate a label from an arbitrary URL domain).
    """
    plat_norm = (platform or "").strip().lower()
    acct_norm = (account or "").strip().upper()
    server_norm = (server or "").strip().upper()

    if plat_norm and acct_norm:
        label = _LOOKUP_BY_PLATFORM_ACCOUNT.get((plat_norm, acct_norm))
        if label is not None:
            return label

    if plat_norm in _LOOKUP_BY_PLATFORM:
        if plat_norm == "facebook" and server_norm and server_norm != "TW":
            return None
        return _LOOKUP_BY_PLATFORM[plat_norm]

    if url:
        for pattern, label in _LOOKUP_BY_URL_FRAGMENT:
            if pattern.search(url):
                if label == "TW-Facebook" and server_norm and server_norm != "TW":
                    return None
                return label

    return None


def deduplicate_labels(labels: list[str]) -> list[str]:
    """Deduplicate short labels while preserving first-seen order."""
    seen: set[str] = set()
    out: list[str] = []
    for raw in labels:
        lbl = (raw or "").strip()
        if not lbl or lbl in seen:
            continue
        seen.add(lbl)
        out.append(lbl)
    return out


def render_sources_footer(labels: list[str]) -> str:
    """Build the ``Sources: <comma-separated labels>`` line, or empty string."""
    deduped = deduplicate_labels(list(labels or []))
    if not deduped:
        return ""
    return f"Sources: {', '.join(deduped)}"


__all__ = [
    "ALLOWED_SHORT_LABELS",
    "short_label_for",
    "deduplicate_labels",
    "render_sources_footer",
]
