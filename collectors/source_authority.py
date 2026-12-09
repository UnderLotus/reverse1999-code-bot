"""
R1999 Code Bot v2 — Source authority ladder.

Single source of truth for "which row wins when two sources observe the same
``(code, server)`` in one cycle". Lower rank = higher authority.

Closed ladder
-------------
::

    OFFICIAL = 1        # Official TW Facebook (FetchRSS)
    PUBLIC_WIKI = 2     # Wikiru JP wiki
    COMMUNITY_FEED = 3  # Reddit GL (r/Reverse1999Codes / r/Reverse1999)
    BAHAMUT = 4         # Bahamut community aggregation thread (TW / JP / GL)
"""

from __future__ import annotations

OFFICIAL = "official"
PUBLIC_WIKI = "public_wiki"
COMMUNITY_FEED = "community_feed"
BAHAMUT = "bahamut"
# Kept for backwards compatibility with provenance rows written before v2.0.
ATTRIBUTABLE_GUIDE = "attributable_guide"

SOURCE_AUTHORITY_RANK: dict[str, int] = {
    OFFICIAL: 1,
    PUBLIC_WIKI: 2,
    COMMUNITY_FEED: 3,
    ATTRIBUTABLE_GUIDE: 3,
    BAHAMUT: 4,
}

_PLATFORM_AUTHORITY: dict[str, str] = {
    "facebook": OFFICIAL,
    "wikiru_jp": PUBLIC_WIKI,
    "reddit_gl": COMMUNITY_FEED,
    "bahamut": BAHAMUT,
}


def authority_for_platform(platform: str) -> str:
    """Return the authority label for a given ``platform`` string.

    Unknown platforms map conservatively to ``"bahamut"`` (lowest tier).
    """
    if not platform:
        return BAHAMUT
    return _PLATFORM_AUTHORITY.get(platform.strip().lower(), BAHAMUT)


def rank_for_authority(authority: str) -> int:
    """Return the numeric rank for an authority label (lower = stronger)."""
    if not authority:
        return max(SOURCE_AUTHORITY_RANK.values()) + 1
    return SOURCE_AUTHORITY_RANK.get(
        authority.strip().lower(),
        max(SOURCE_AUTHORITY_RANK.values()) + 1,
    )


__all__ = [
    "OFFICIAL",
    "PUBLIC_WIKI",
    "COMMUNITY_FEED",
    "ATTRIBUTABLE_GUIDE",
    "BAHAMUT",
    "SOURCE_AUTHORITY_RANK",
    "authority_for_platform",
    "rank_for_authority",
]
