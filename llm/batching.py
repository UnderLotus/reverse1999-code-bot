"""
R1999 Code Bot v2 — LLM batching utilities.

Provides token-aware batch splitting so that LLM prompts stay under
LLM_MAX_INPUT_TOKENS while maximising throughput per request.
"""

from __future__ import annotations

import config
from llm.prompts import (
    SYSTEM_PROMPT,
    estimate_tokens,
    estimate_prompt_tokens,
)


def _post_entry_tokens(post: dict) -> int:
    """Estimate tokens for a single post's entry in the JSON prompt."""
    import json
    entry = {
        "id": post["id"],
        "text": post.get("text", ""),
        "account": post.get("account", ""),
        "server": post.get("server", "UNKNOWN"),
    }
    return estimate_tokens(json.dumps(entry, ensure_ascii=False))


def make_batches(posts: list[dict], system_prompt: str = SYSTEM_PROMPT) -> list[list[dict]]:
    """
    Split a list of posts into batches that respect token limits.

    Strategy
    --------
    - Hard cap: never exceed LLM_MAX_INPUT_TOKENS for a single batch.
    - Soft target: aim for LLM_BATCH_TARGET_TOKENS but allow up to MAX.
    - Size cap: never put more than LLM_BATCH_MAX_POSTS in one batch.
    - Oversized single post: if one post alone exceeds MAX, truncate its
      text and mark it (caller should handle text_truncated flag).

    Returns
    -------
    List of batches, each a list of post dicts.
    """
    batches: list[list[dict]] = []
    current_batch: list[dict] = []

    for post in posts:
        post_tokens = _post_entry_tokens(post)
        single_post_max = config.LLM_MAX_INPUT_TOKENS

        # If this single post already exceeds the limit, truncate it first
        # so the batch always stays within LLM_MAX_INPUT_TOKENS.
        if post_tokens > single_post_max:
            # Finalise any pending batch first
            if current_batch:
                batches.append(current_batch)
                current_batch = []
            batches.append([truncate_post_text(post, system_prompt=system_prompt)])
            continue

        # Check if adding this post would exceed MAX_INPUT_TOKENS
        # We need to recalculate full prompt tokens for the tentative batch
        tentative = current_batch + [post]
        tentative_prompt_tokens = estimate_prompt_tokens(tentative, system_prompt)

        if (
            len(tentative) > config.LLM_BATCH_MAX_POSTS
            or tentative_prompt_tokens > config.LLM_MAX_INPUT_TOKENS
        ):
            # Push current batch and start a new one with this post
            if current_batch:
                batches.append(current_batch)
            # Verify the single-post batch itself is within limit; if not, truncate.
            post_estimate = estimate_prompt_tokens([post], system_prompt)
            if post_estimate > config.LLM_MAX_INPUT_TOKENS:
                current_batch = [truncate_post_text(post, system_prompt=system_prompt)]
            else:
                current_batch = [post]
        else:
            current_batch.append(post)

    if current_batch:
        batches.append(current_batch)

    return batches


def truncate_post_text(
    post: dict,
    max_chars: int | None = None,
    system_prompt: str = SYSTEM_PROMPT,
) -> dict:
    """
    Return a copy of the post with text truncated so estimated prompt tokens
    for the single post stay under LLM_MAX_INPUT_TOKENS.

    max_chars overrides the auto-calculated character limit (useful for
    force-truncation when the caller needs a hard ceiling).

    The original text is preserved under ``original_text`` for logging/debugging.
    """
    if max_chars is None:
        # Derive max chars from token budget:
        #   max_tokens = LLM_MAX_INPUT_TOKENS - system_prompt_tokens - overhead
        #   overhead ≈ 50 tokens (response budget, JSON structure, etc.)
        system_tokens = estimate_tokens(system_prompt)
        overhead = 200  # extra breathing room
        available = config.LLM_MAX_INPUT_TOKENS - system_tokens - overhead
        ratio = config.LLM_PROMPT_TOKEN_CHAR_RATIO
        max_chars = max(10, int(available / ratio)) if ratio > 0 else available

    truncated = dict(post)
    original = post.get("text", "")
    if len(original) > max_chars:
        # Preserve both the beginning and the end of long collection posts.
        # Bahamut first-floor lists can append fresh codes near the tail; prefix-only
        # truncation would silently drop exactly the data we need to extract.
        marker = "\n...[truncated middle]...\n"
        if max_chars > len(marker) + 20:
            half = (max_chars - len(marker)) // 2
            tail_chars = max_chars - len(marker) - half
            truncated["text"] = original[:half] + marker + original[-tail_chars:]
        else:
            truncated["text"] = original[:max_chars]
        truncated["text_truncated"] = True
        truncated["original_text"] = original
    else:
        truncated["text_truncated"] = False
    return truncated