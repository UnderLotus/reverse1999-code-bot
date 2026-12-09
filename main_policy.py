"""
main_policy.py
================

Pure policy helpers for the 4-source architecture:
  - JP: Wikiru JP + Bahamut
  - GL: Reddit GL + Bahamut
  - TW: Facebook TW + Bahamut

Health rule:
  - A single source failure records ``<source>_source_unavailable`` (non-fatal).
  - A server-level health fail occurs only when BOTH a server's dedicated
    source AND the shared Bahamut fallback fail in the same cycle:
      * ``not facebook_ok and not bahamut_ok`` -> ``facebook_and_bahamut_unavailable``
      * ``not wikiru_ok and not bahamut_ok``   -> ``wikiru_and_bahamut_unavailable``
      * ``not reddit_ok and not bahamut_ok``   -> ``reddit_and_bahamut_unavailable``
  - Checkpoint updates are independent per source: each source advances iff
    its own collector succeeded AND returned a non-None update.
"""

from typing import Any

# ── Per-source unavailable tags ───────────────────────────────────────────────
TAG_FACEBOOK_SOURCE_UNAVAILABLE = "facebook_source_unavailable"
TAG_BAHAMUT_SOURCE_UNAVAILABLE = "bahamut_source_unavailable"
TAG_WIKIRU_SOURCE_UNAVAILABLE = "wikiru_source_unavailable"
TAG_REDDIT_SOURCE_UNAVAILABLE = "reddit_source_unavailable"

# ── Server-level health fail tags (dedicated source + Bahamut both down) ──────
TAG_FACEBOOK_AND_BAHAMUT_UNAVAILABLE = "facebook_and_bahamut_unavailable"
TAG_WIKIRU_AND_BAHAMUT_UNAVAILABLE = "wikiru_and_bahamut_unavailable"
TAG_REDDIT_AND_BAHAMUT_UNAVAILABLE = "reddit_and_bahamut_unavailable"

SERVER_HEALTH_FAIL_TAGS = frozenset({
    TAG_FACEBOOK_AND_BAHAMUT_UNAVAILABLE,
    TAG_WIKIRU_AND_BAHAMUT_UNAVAILABLE,
    TAG_REDDIT_AND_BAHAMUT_UNAVAILABLE,
})

TAG_SERVER_HEALTH_FAIL = "server_health_fail"

# ── Source identifiers for checkpoint policy ──────────────────────────────────
SOURCE_NAME_FACEBOOK = "facebook"
SOURCE_NAME_BAHAMUT = "bahamut"
SOURCE_NAME_WIKIRU = "wikiru"
SOURCE_NAME_REDDIT = "reddit"


def compute_source_unavailable_tags(
    facebook_ok: bool,
    bahamut_ok: bool,
    wikiru_ok: bool = True,
    reddit_ok: bool = True,
) -> list[str]:
    """Compute ordered ``source_unavailable`` tags from per-source health."""
    tags: list[str] = []
    if not facebook_ok:
        tags.append(TAG_FACEBOOK_SOURCE_UNAVAILABLE)
    if not bahamut_ok:
        tags.append(TAG_BAHAMUT_SOURCE_UNAVAILABLE)
    if not wikiru_ok:
        tags.append(TAG_WIKIRU_SOURCE_UNAVAILABLE)
    if not reddit_ok:
        tags.append(TAG_REDDIT_SOURCE_UNAVAILABLE)

    if not facebook_ok and not bahamut_ok:
        tags.append(TAG_FACEBOOK_AND_BAHAMUT_UNAVAILABLE)
    if not wikiru_ok and not bahamut_ok:
        tags.append(TAG_WIKIRU_AND_BAHAMUT_UNAVAILABLE)
    if not reddit_ok and not bahamut_ok:
        tags.append(TAG_REDDIT_AND_BAHAMUT_UNAVAILABLE)
    return tags


def has_server_health_fail(source_unavailable_tags: list[str] | tuple[str, ...]) -> bool:
    """Return True iff at least one server lost both its dedicated source and Bahamut."""
    return any(tag in SERVER_HEALTH_FAIL_TAGS for tag in source_unavailable_tags)


def should_pipeline_status_fail(
    server_health_fail: bool,
    llm_should_alarm: bool,
    llm_extraction_failed: bool,
) -> bool:
    """Return True iff the pipeline run status should be marked ``failed``."""
    return bool(server_health_fail or llm_should_alarm or llm_extraction_failed)


CheckpointDecision = tuple[str, Any | None, bool]


def decide_checkpoint_actions(
    facebook_ok: bool,
    bahamut_ok: bool,
    facebook_update: Any,
    bahamut_update: Any,
    *,
    wikiru_ok: bool = True,
    reddit_ok: bool = True,
    wikiru_update: Any = None,
    reddit_update: Any = None,
) -> list[CheckpointDecision]:
    """Return independent per-source checkpoint advance decisions."""
    return [
        (SOURCE_NAME_FACEBOOK, facebook_update, bool(facebook_ok and facebook_update is not None)),
        (SOURCE_NAME_BAHAMUT, bahamut_update, bool(bahamut_ok and bahamut_update is not None)),
        (SOURCE_NAME_WIKIRU, wikiru_update, bool(wikiru_ok and wikiru_update is not None)),
        (SOURCE_NAME_REDDIT, reddit_update, bool(reddit_ok and reddit_update is not None)),
    ]
