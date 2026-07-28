"""
R1999 Code Bot v2 — Source authority ladder.

Per ``t_e99d6284`` body item 4: ``Before storage insertion, reconcile
same-cycle duplicate (normalized code, server) observations by source
authority and field quality so an incomplete Bahamut row cannot beat
a complete official Facebook row.``

The ladder is the single source of truth for "which row wins when two
sources observe the same (code, server) in one cycle". Lower number =
higher authority. The reconciliation layer
(``collectors.reconcile_same_cycle``) consumes the rank to break
ties.

Closed ladder
-------------
::

    OFFICIAL = 1           # FetchRSS / official Facebook, official X
    PUBLIC_WIKI = 2        # Fandom MediaWiki API, Wikiru JP wiki
    ATTRIBUTABLE_GUIDE = 3 # Pocket Tactics, Eurogamer, etc.
    BAHAMUT = 4            # SeSe-maintained forum thread (legacy)

Why the order matters
--------------------
The Bahamut-replacement investigation (parent task ``t_9d3a4ba9``,
comment 322) found that the live cycle observed ``UP9VYKDG`` with two
different expiries in the same run — ``2026/7/19 23:59`` from the
official Facebook post and ``7/13`` from the Bahamut deterministic
extractor. The Bahamut row won because the pipeline iterated the
source list in order and Bahamut ran before Facebook; an incomplete
Bahamut row silently overwrote the complete Facebook row, which was
then marked expired within minutes. The fix is to rank by authority
first, so a higher-authority row always beats a Bahamut row regardless
of which one is observed first.

The ladder is also the contract for the formatter's ``Sources:``
footer: the WINNING row's authority determines the primary label, and
the formatter aggregates labels from ALL observing sources.
"""

from __future__ import annotations

from typing import Optional


# ── Closed authority labels ────────────────────────────────────────────────

OFFICIAL = "official"
PUBLIC_WIKI = "public_wiki"
ATTRIBUTABLE_GUIDE = "attributable_guide"
BAHAMUT = "bahamut"

# Lower number = higher authority.
SOURCE_AUTHORITY_RANK: dict[str, int] = {
    OFFICIAL: 1,
    PUBLIC_WIKI: 2,
    ATTRIBUTABLE_GUIDE: 3,
    BAHAMUT: 4,
}


# ── Platform → authority mapping ──────────────────────────────────────────
# Same shape as the existing collectors/source_labels.short_label_for
# mapping — keyed by the post's ``platform`` column.
_PLATFORM_AUTHORITY: dict[str, str] = {
    # Official direct / feed
    "facebook": OFFICIAL,
    "twitter": OFFICIAL,
    # Public wiki API
    "fandom_gl": PUBLIC_WIKI,
    "wikiru_jp": PUBLIC_WIKI,
    # Attributable guide (third-party news / strategy site with a
    # byline)
    "pockettactics_gl": ATTRIBUTABLE_GUIDE,
    # Bahamut forum (legacy, optional)
    "bahamut": BAHAMUT,
}


def authority_for_platform(platform: str) -> str:
    """Return the authority label for a given ``platform`` string.

    Unknown platforms are conservatively mapped to ``"bahamut"`` (the
    lowest tier) so they never silently beat a known source. Callers
    that need a different fallback can pass the explicit authority
    label into the reconciler directly.
    """
    if not platform:
        return BAHAMUT
    return _PLATFORM_AUTHORITY.get(platform.strip().lower(), BAHAMUT)


def rank_for_authority(authority: str) -> int:
    """Return the numeric rank for an authority label.

    Unknown authorities are given a rank strictly greater than any
    known tier so they never win the reconciliation. This is the
    defensive companion to ``authority_for_platform``: an unknown
    platform returns ``"bahamut"``, and an unknown label returns a
    rank worse than ``"bahamut"``.
    """
    if not authority:
        # No authority metadata: treat as unknown (worst).
        return max(SOURCE_AUTHORITY_RANK.values()) + 1
    return SOURCE_AUTHORITY_RANK.get(
        authority.strip().lower(),
        max(SOURCE_AUTHORITY_RANK.values()) + 1,
    )


__all__ = [
    "OFFICIAL",
    "PUBLIC_WIKI",
    "ATTRIBUTABLE_GUIDE",
    "BAHAMUT",
    "SOURCE_AUTHORITY_RANK",
    "authority_for_platform",
    "rank_for_authority",
]
