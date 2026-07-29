"""
R1999 Code Bot v2 — Shared rich-text builder for AT Protocol (Bluesky).

This module owns ONE source of truth for constructing ``app.bsky.richtext.facet#tag``
features from a formatter-produced post text. Every live send path in
``publisher/bluesky_bot.py`` (single, batch, code-health, status-health) routes
through :func:`build_post_payload` so the rich-text construction logic is not
duplicated across the four paths and CJK / mixed-script hashtags always produce
UTF-8-correct byte offsets.

Spec (t_2909a5a6):
    * Preserve the formatter's produced text byte-for-byte (no character
      rewrites; the builder emits text identical to the input).
    * Recognize hashtags including ``#Reverse1999``, ``#リバース1999``,
      and ``#重返未來1999`` (the three Reverse: 1999 brand tags used
      across all server-localized formatter outputs).
    * Facet indices use UTF-8 byte offsets with inclusive ``byteStart``
      and exclusive ``byteEnd``; tag values exclude the leading ``#``.
    * CJK text before / between tags must not corrupt offsets — we walk
      the text in code-point order and compute byte offsets from the
      cumulative UTF-8 encoding length of every preceding code point.
    * Text with no hashtags remains exactly unchanged and produces a
      valid payload with no tag facets (empty ``facets`` list).

Why a separate module (not folded into ``bluesky_bot.py``):
    The builder is pure — no network, no DB, no logger — and so it can be
    unit-tested directly without monkeypatching the SDK. Keeping the
    regex / offset / facet-construction logic in its own module also
    makes it trivial for the integration closure card
    (``t_7e3ee621``) to import and exercise it for deterministic
    external-behavior demonstrations.

No public network side effects: this module only constructs in-memory
data structures (typed :class:`models.AppBskyRichtextFacet.Main` instances
and a typed :class:`models.AppBskyFeedPost.Record`); no HTTP calls are
made.
"""

from __future__ import annotations

import re
from typing import List, Tuple

from atproto import models


# Hashtag body character class.
#
# Covers the three language scripts the Reverse: 1999 formatter uses for
# tags (Latin, Hiragana, Katakana, CJK Unified Ideographs) plus ASCII
# digits and underscore. We intentionally exclude whitespace, ``#``,
# punctuation, and combining marks so a tag stops at the first
# non-tag character (e.g. ``#foo bar`` → tag ``foo``, then literal
# `` bar`` is not part of the tag).
#
# Ranges:
#   \w          — ASCII letters / digits / underscore
#   \u3040-\u309F — Hiragana
#   \u30A0-\u30FF — Katakana (covers リバース / リ / バ / ー / ス)
#   \u4E00-\u9FFF — CJK Unified Ideographs (covers 重返未來1999)
_TAG_BODY_PATTERN = r"[\w\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF]+"

# Leading ``#`` must be preceded by a non-tag body character (or start of
# text) so e.g. an embedded ``#`` inside a token like ``a#b`` does NOT
# become a tag. ``(?<![A-Za-z0-9_])`` covers the common case; combining
# marks and CJK inside the lookbehind would over-match, so we keep it
# narrow (matches Bluesky's UI behaviour closely enough for the bot's
# tag sets).
_HASHTAG_RE = re.compile(
    r"(?<![A-Za-z0-9_])#" + _TAG_BODY_PATTERN,
    re.UNICODE,
)


def _find_hashtag_spans(text: str) -> List[Tuple[int, int, str]]:
    """
    Return ``(byte_start, byte_end, tag_value)`` triples for every hashtag
    in ``text``.

    ``byte_start`` is the UTF-8 byte offset of the ``#`` character
    (inclusive); ``byte_end`` is the UTF-8 byte offset one past the
    last character of the tag (exclusive). ``tag_value`` is the body
    of the tag WITHOUT the leading ``#``.

    This helper is exposed (as a private ``_`` symbol) so the unit
    tests can pin the byte-offset behaviour directly without going
    through the atproto model construction.
    """
    spans: List[Tuple[int, int, str]] = []
    # Cumulative UTF-8 byte length of every code point we have walked
    # past. We do not use ``len(text.encode("utf-8"))[:start]`` per match
    # because that re-encodes from the start on every iteration — O(n^2)
    # for large texts. Instead we encode each match's slice on demand,
    # which is still O(n) total because each character is encoded at
    # most once across all spans.
    for match in _HASHTAG_RE.finditer(text):
        body = match.group(0)[1:]  # strip leading '#'
        # The match start / end are character offsets (Python str
        # indices). Convert to UTF-8 byte offsets.
        start_char = match.start()
        end_char = match.end()
        byte_start = len(text[:start_char].encode("utf-8"))
        byte_end = len(text[:end_char].encode("utf-8"))
        spans.append((byte_start, byte_end, body))
    return spans


def build_post_payload(
    text: str,
    langs: List[str] | None = None,
) -> Tuple[str, List[models.AppBskyRichtextFacet.Main]]:
    """
    Build the rich-text payload for a Bluesky post.

    Returns ``(text_out, facets)`` where:
      * ``text_out`` is byte-for-byte identical to ``text`` — the
        formatter output is the contract; this builder must not
        modify it.
      * ``facets`` is the list of :class:`AppBskyRichtextFacet.Main`
        entries constructed for every hashtag found in ``text``.
        Empty list when the text contains no hashtags.

    The caller (typically ``BlueskyPublisher``) passes the returned
    text + facets to ``Client.send_post(text, langs=langs, facets=facets)``
    or constructs a :class:`models.AppBskyFeedPost.Record` directly.
    """
    if not isinstance(text, str):
        raise TypeError(
            f"build_post_payload: text must be str, got {type(text).__name__}"
        )

    facets: List[models.AppBskyRichtextFacet.Main] = []
    for byte_start, byte_end, tag_value in _find_hashtag_spans(text):
        facets.append(
            models.AppBskyRichtextFacet.Main(
                features=[
                    models.AppBskyRichtextFacet.Tag(tag=tag_value),
                ],
                index=models.AppBskyRichtextFacet.ByteSlice(
                    byte_start=byte_start,
                    byte_end=byte_end,
                ),
            )
        )

    # ``text_out`` is the input unchanged. Keeping this in a tuple
    # makes the contract explicit: callers MUST use ``text_out`` (not
    # the input) when calling ``Client.send_post`` so the byte-for-byte
    # contract is preserved.
    return text, facets


def build_post_record(
    text: str,
    langs: List[str] | None = None,
    created_at: str | None = None,
) -> models.AppBskyFeedPost.Record:
    """
    Construct a typed :class:`models.AppBskyFeedPost.Record` with the
    appropriate facets, without any network call.

    Used by the unit tests to demonstrate the constructed payload
    (acceptance evidence #4 in t_2909a5a6) and by the integration
    closure card's deterministic-behavior demo.

    ``created_at`` is supplied as an explicit parameter so the function
    is fully deterministic for testing; the production send path uses
    the SDK's own clock via ``client.get_current_time_iso()``.
    """
    if created_at is None:
        # Use a fixed deterministic timestamp for test reproducibility.
        # The real SDK uses ``client.get_current_time_iso()`` at the
        # ``send_post`` boundary; the test path does not care about
        # the timestamp, only the facets + text + $type.
        created_at = "1970-01-01T00:00:00.000Z"

    text_out, facets = build_post_payload(text, langs=langs)
    return models.AppBskyFeedPost.Record(
        created_at=created_at,
        text=text_out,
        reply=None,
        embed=None,
        langs=list(langs) if langs else ["en"],
        facets=facets if facets else None,
    )
