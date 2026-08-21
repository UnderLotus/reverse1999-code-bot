"""
R1999 Code Bot v2 — Coarse filter engine.

Posts from every configured collector are passed straight to the LLM. The
score remains stored for observability only; it is not a correctness gate.
"""

from filters.signals import evaluate_all_signals
import config


_LLM_DIRECT_PLATFORMS = frozenset({
    "twitter",
    "facebook",
    "bahamut",
    "wikiru_jp",
    "fandom_gl",
    "pockettactics_gl",
})


def coarse_filter(
    text: str,
    is_retweet: bool = False,
    has_image: bool = False,
    platform: str = "",
) -> dict:
    """
    Score one post and decide whether it reaches extraction.

    Every configured source platform passes to its source-specific LLM
    prompt. The lexical score only gates legacy/unknown source types.
    """
    result = evaluate_all_signals(
        text=text,
        is_retweet=is_retweet,
        has_image=has_image,
        platform=platform,
    )

    score = result["total_score"]
    matched_signals = list(result["matched_signals"])
    platform_key = (platform or "").lower()

    if platform_key in _LLM_DIRECT_PLATFORMS:
        score = max(score, config.COARSE_FILTER_SCORE_PASS)
        matched_signals.append("source:llm_direct")

    if score >= config.COARSE_FILTER_SCORE_PASS:
        return {
            "passed": True,
            "score": score,
            "matched_signals": matched_signals,
            "verdict": "passed",
        }
    if score >= config.COARSE_FILTER_SCORE_HOLD:
        return {
            "passed": False,
            "score": score,
            "matched_signals": matched_signals,
            "verdict": "held",
        }
    return {
        "passed": False,
        "score": score,
        "matched_signals": matched_signals,
        "verdict": "discarded",
    }
