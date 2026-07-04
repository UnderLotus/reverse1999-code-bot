"""
R1999 Code Bot v2 — Signal definitions for coarse filtering.

Multi-language keyword banks, code pattern extractors, and structural signals.
⚠️ WARNING: Never use ASCII-only patterns like [A-Za-z0-9]+ — they will
   silently miss CJK (Japanese / Chinese) codes.
"""

import re


# ── Keyword banks ────────────────────────────────────────────────────────────

# Positive keywords (code signals) — multilingual
POSITIVE_KEYWORDS_EN = [
    "exchange code",
    "redeem code",
    "gift code",
    "coupon code",
    "redemption code",
]

POSITIVE_KEYWORDS_JP = [
    "交換コード",
    "ギフトコード",
    "シリアルコード",
    "コード報酬",
]

POSITIVE_KEYWORDS_TW = [
    "兌換碼",
    "禮包碼",
    "補給福利",
    "虛寶碼",
    "兌換碼獎勵",
    "獎勵加碼",
    "領取期限",
    "兌換期限",
    "序號",
]

# Negative keywords (non-code signals)
NEGATIVE_KEYWORDS_EN = [
    "giveaway",
    "fanart",
    "fanwork",
    "trailer",
    "maintenance",
    "fan event",
]

NEGATIVE_KEYWORDS_JP = [
    "メンテナンス",
    "プレゼント",
]

NEGATIVE_KEYWORDS_TW = [
    "維護公告",
    "粉絲",
    "二創",
    "抽獎",
]


# ── Known non-code templates (S4 exclusion) ──────────────────────────────────
# Full-text or prefix matches that are definitely not redeem codes.
KNOWN_NON_CODE_TEMPLATES = [
    "Version",          # "Version 3.5 Trailer — ..."
    "Tap the butterfly",  # engagement post
    "Time-Limited Event Banner",  # banner announcement
    "Fanwork Event",
    "Fanwork",
    "入會試煉",           # TW event post
]


# ── Code pattern regexes ─────────────────────────────────────────────────────

# ASCII PascalCase (e.g. PaperCuttingHeron, KungFuOfficerDebut)
RE_PASCAL_CASE = re.compile(r'\b[A-Z][a-z]+(?:[A-Z][a-z]+)+\b')

# ASCII alphanumeric with digits, 5-16 chars (e.g. 5YRBRF9, T7DY9VEF)
RE_ALPHANUMERIC = re.compile(r'\b[A-Za-z0-9]{5,16}\b')

# ASCII mixed with digits (e.g. 7StarRocket1999)
RE_MIXED_DIGITS = re.compile(r'\b[A-Za-z][A-Za-z0-9]{4,24}\b')

# Japanese text (Hiragana + Katakana + Kanji), 4-20 chars
RE_JAPANESE = re.compile(
    r'[\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF]{4,20}'
)

# Chinese text (CJK Unified + fullwidth forms), 4-20 chars
RE_CHINESE = re.compile(
    r'[\u4E00-\u9FFF\u3000-\u303F\uFF00-\uFFEF]{4,20}'
)

# Mixed CJK-ASCII (e.g. 菲林Store菲林多)
RE_MIXED_CJK = re.compile(
    r'(?=[\u4E00-\u9FFF])[\u4E00-\u9FFF\u3040-\u309FA-Za-z0-9]{4,20}'
)


# ── Signal scoring ───────────────────────────────────────────────────────────

def signal_s1_keywords(text: str) -> tuple:
    """
    S1: Keyword matching.

    Returns (score_delta, matched_signals) where score_delta is the net change
    from positive + negative keyword matches.
    """
    text_lower = text.lower()
    matched = []
    score = 0

    for kw in POSITIVE_KEYWORDS_EN:
        if kw in text_lower:
            score += 3
            matched.append(f"keyword_EN:{kw}")

    for kw in POSITIVE_KEYWORDS_JP:
        if kw in text:
            score += 3
            matched.append(f"keyword_JP:{kw}")

    for kw in POSITIVE_KEYWORDS_TW:
        if kw in text:
            score += 3
            matched.append(f"keyword_TW:{kw}")

    for kw in NEGATIVE_KEYWORDS_EN:
        if kw in text_lower:
            # Special handling: "giveaway code" or "giveaway" + "code" nearby
            # is still positive, but bare "giveaway" is negative
            if kw == "giveaway":
                if _giveaway_is_positive(text_lower):
                    score += 1
                    matched.append(f"keyword_EN:giveaway_positive")
                else:
                    score -= 2
                    matched.append(f"keyword_EN:giveaway_negative")
            else:
                score -= 2
                matched.append(f"keyword_EN:{kw}_negative")

    for kw in NEGATIVE_KEYWORDS_JP:
        if kw in text:
            score -= 2
            matched.append(f"keyword_JP:{kw}_negative")

    for kw in NEGATIVE_KEYWORDS_TW:
        if kw in text:
            score -= 2
            matched.append(f"keyword_TW:{kw}_negative")

    return score, matched


def _giveaway_is_positive(text_lower: str) -> bool:
    """Check if 'giveaway' is actually a positive signal (code-related)."""
    # If "code" appears near "giveaway", consider it positive
    return "code" in text_lower


def signal_s2_code_patterns(text: str) -> tuple:
    """
    S2: Code pattern matching.

    Returns (score_delta, matched_patterns) based on the types of code-like
    strings found in the text. ⚠️ CJK patterns included — not ASCII-only!
    """
    matched = []
    score = 0

    # ASCII PascalCase → +2
    if RE_PASCAL_CASE.search(text):
        score += 2
        matched.append("pattern:ASCII_PascalCase")

    # ASCII alphanumeric → +2
    if RE_ALPHANUMERIC.search(text):
        score += 2
        matched.append("pattern:ASCII_alphanumeric")

    # ASCII mixed with digits → +2
    if RE_MIXED_DIGITS.search(text):
        score += 2
        matched.append("pattern:ASCII_mixed_digits")

    # Japanese text → +1 (needs keyword context)
    if RE_JAPANESE.search(text):
        score += 1
        matched.append("pattern:Japanese_text")

    # Chinese text → +1 (needs keyword context)
    if RE_CHINESE.search(text):
        score += 1
        matched.append("pattern:Chinese_text")

    # Mixed CJK-ASCII → +1
    if RE_MIXED_CJK.search(text):
        score += 1
        matched.append("pattern:Mixed_CJK_ASCII")

    return score, matched


def signal_s3_structural(text: str, is_retweet: bool, has_image: bool, platform: str = "") -> tuple:
    """
    S3: Structural signals (RT, image-only, reply, text length).
    """
    matched = []
    score = 0

    # Pure retweet → exclude immediately
    if is_retweet:
        score -= 99
        matched.append("structural:retweet")

    # Pure image, no real text content
    if has_image and len(text.strip()) < 20:
        score -= 99
        matched.append("structural:image_only")

    # Text too short (likely not a code post)
    if len(text.strip()) < 10:
        score -= 1
        matched.append("structural:text_too_short")

    # Text too long (code posts are usually concise).
    # Facebook posts (long event announcements, maintenance notices) are exempt.
    if platform != "facebook" and len(text.strip()) > 500:
        score -= 1
        matched.append("structural:text_too_long")

    return score, matched


def signal_s4_known_non_code(text: str) -> tuple:
    """
    S4: Known non-code template exclusion.

    Match against fixed templates that are definitely not redeem codes.
    """
    matched = []
    score = 0
    text_stripped = text.strip()

    for tmpl in KNOWN_NON_CODE_TEMPLATES:
        if text_stripped.startswith(tmpl):
            score -= 3
            matched.append(f"known_non_code:{tmpl}")
            break  # one template match is enough

    # Also check for giveaway-style text that is NOT a code
    if "giveaway" in text.lower() and "code" not in text.lower():
        # RT giveaway without code keyword
        if "rt" in text.lower() or "retweet" in text.lower():
            score -= 2
            matched.append("known_non_code:rt_giveaway")

    return score, matched


# ── Full scoring ─────────────────────────────────────────────────────────────

def evaluate_all_signals(
    text: str,
    is_retweet: bool = False,
    has_image: bool = False,
    platform: str = "",
) -> dict:
    """
    Run all four signal groups against a post.

    Returns dict with:
        total_score: int
        passed: bool
        matched_signals: list[str]
    """
    s1_score, s1_matched = signal_s1_keywords(text)
    s2_score, s2_matched = signal_s2_code_patterns(text)
    s3_score, s3_matched = signal_s3_structural(text, is_retweet, has_image, platform=platform)
    s4_score, s4_matched = signal_s4_known_non_code(text)

    total = s1_score + s2_score + s3_score + s4_score
    all_signals = s1_matched + s2_matched + s3_matched + s4_matched

    return {
        "total_score": total,
        "matched_signals": all_signals,
    }
