"""
R1999 Code Bot v2 — Coarse filter engine.

Multi-signal scoring (see §2.3 of research report):
  score >= 3  → pass (send to LLM fine filter)
  score 1-2   → hold (re-evaluate next round)
  score <= 0  → discard
"""

from filters.signals import evaluate_all_signals
import config


def coarse_filter(
    text: str,
    is_retweet: bool = False,
    has_image: bool = False,
    platform: str = "",
) -> dict:
    """
    Run the coarse filter on a single post's text.

    Returns:
        passed: bool       — True if score >= pass threshold
        score: int
        matched_signals: list[str]
        verdict: str       — "passed", "held", or "discarded"
    """
    result = evaluate_all_signals(
        text=text,
        is_retweet=is_retweet,
        has_image=has_image,
        platform=platform,
    )

    score = result["total_score"]

    if score >= config.COARSE_FILTER_SCORE_PASS:
        return {
            "passed": True,
            "score": score,
            "matched_signals": result["matched_signals"],
            "verdict": "passed",
        }
    elif score >= config.COARSE_FILTER_SCORE_HOLD:
        return {
            "passed": False,
            "score": score,
            "matched_signals": result["matched_signals"],
            "verdict": "held",
        }
    else:
        return {
            "passed": False,
            "score": score,
            "matched_signals": result["matched_signals"],
            "verdict": "discarded",
        }
