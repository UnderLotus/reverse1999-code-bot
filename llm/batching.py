"""Token-aware source batching without lossy content truncation."""

from __future__ import annotations

import config
from llm.prompts import SYSTEM_PROMPT, estimate_prompt_tokens, estimate_tokens


def _text_budget_chars(system_prompt: str) -> int:
    system_tokens = estimate_tokens(system_prompt)
    available_tokens = max(
        100,
        config.LLM_MAX_INPUT_TOKENS - system_tokens - 300,
    )
    ratio = config.LLM_PROMPT_TOKEN_CHAR_RATIO
    return max(200, int(available_tokens / ratio)) if ratio > 0 else available_tokens


def split_post_text(post: dict, system_prompt: str = SYSTEM_PROMPT) -> list[dict]:
    """Split one oversized post into overlapping, lossless source-order chunks.

    Chunking is a transport/token-bound operation, not semantic extraction. Every
    character from the source appears in at least one chunk; a small overlap keeps
    values and descriptions together when a boundary lands between lines.
    """
    if estimate_prompt_tokens([post], system_prompt) <= config.LLM_MAX_INPUT_TOKENS:
        return [post]

    original = str(post.get("text", ""))
    budget = _text_budget_chars(system_prompt)
    overlap = min(400, max(80, budget // 50))
    payload_budget = max(100, budget - 80)
    spans: list[tuple[int, int]] = []
    start = 0
    while start < len(original):
        end = min(len(original), start + payload_budget)
        if end < len(original):
            boundary = original.rfind("\n", start + payload_budget // 2, end)
            if boundary > start:
                end = boundary + 1
        spans.append((start, end))
        if end >= len(original):
            break
        start = max(start + 1, end - overlap)

    count = len(spans)
    chunks: list[dict] = []
    for index, (start, end) in enumerate(spans, 1):
        chunk = dict(post)
        chunk["text"] = (
            f"[Source content chunk {index}/{count}]\n"
            + original[start:end]
        )
        chunk["source_chunk_index"] = index
        chunk["source_chunk_count"] = count
        chunk["source_chunk_start"] = start
        chunk["source_chunk_end"] = end
        chunk["source_text_chunked"] = True
        if estimate_prompt_tokens([chunk], system_prompt) > config.LLM_MAX_INPUT_TOKENS:
            raise ValueError(
                "configured token estimate cannot fit a lossless source chunk"
            )
        chunks.append(chunk)
    return chunks


def make_batches(
    posts: list[dict],
    system_prompt: str = SYSTEM_PROMPT,
) -> list[list[dict]]:
    """Batch source posts under hard token/post limits without dropping content."""
    expanded = [
        chunk
        for post in posts
        for chunk in split_post_text(post, system_prompt=system_prompt)
    ]
    batches: list[list[dict]] = []
    current: list[dict] = []
    for post in expanded:
        tentative = current + [post]
        if current and (
            len(tentative) > config.LLM_BATCH_MAX_POSTS
            or estimate_prompt_tokens(tentative, system_prompt)
            > config.LLM_MAX_INPUT_TOKENS
        ):
            batches.append(current)
            current = [post]
        else:
            current = tentative
    if current:
        batches.append(current)
    return batches


__all__ = ["make_batches", "split_post_text"]
