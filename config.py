"""
R1999 Code Bot v2 — Configuration

Active 4-source architecture:
  - JP: Wikiru JP + Bahamut
  - GL: Reddit GL RSS + Bahamut
  - TW: Facebook FetchRSS + Bahamut

All deployment-specific values (LLM endpoint, API key, model, FetchRSS feed
URL, Bluesky handle / app password) are sourced exclusively from process environment
variables. Importing this module is fail-safe: callers that require a variable
use ``require_env()`` (which raises ``MissingEnvError``) at runtime rather than
at import time.
"""

import os
from typing import cast


class MissingEnvError(RuntimeError):
    """Raised when a required environment variable is unset or empty."""


def require_env(name: str) -> str:
    """Return process env ``name`` or raise ``MissingEnvError``."""
    value = os.getenv(name)
    if not value:
        raise MissingEnvError(
            f"Required environment variable {name!r} is not set. "
            f"See .env.example for the expected name and a placeholder."
        )
    return value


def require_all(names):
    """Resolve all required env names, reporting every missing key at once."""
    missing = [n for n in names if not os.getenv(n)]
    if missing:
        raise MissingEnvError(
            "Required environment variables are not set: "
            + ", ".join(repr(n) for n in missing)
            + ". See .env.example for placeholders."
        )
    return cast(dict, {n: os.getenv(n) for n in names})


def env_flag(name: str, default: bool = True) -> bool:
    """Read a boolean feature flag from process environment."""
    raw = os.getenv(name)
    if raw is None:
        return default
    normalised = raw.strip().lower()
    if not normalised:
        return default
    if normalised in {"true", "1", "yes", "on"}:
        return True
    if normalised in {"false", "0", "no", "off"}:
        return False
    return default


# ── Database ─────────────────────────────────────────────────────────────────
DB_PATH = os.getenv("DB_PATH", "data/r1999_codes.db")

# ── Shared Jina Reader transport ──────────────────────────────────────────────
JINA_READER_BASE_URL = os.getenv("JINA_READER_BASE_URL", "https://r.jina.ai")
JINA_READER_MAX_BODY_BYTES = int(
    os.getenv("JINA_READER_MAX_BODY_BYTES", "1048576")
)

# ── Shared web collector retry policy ────────────────────────────────────────
WEB_COLLECTOR_RETRY_MAX_ATTEMPTS = int(os.getenv("WEB_COLLECTOR_RETRY_MAX_ATTEMPTS", "4"))
WEB_COLLECTOR_RETRY_BACKOFF_SECONDS = tuple(
    float(s)
    for s in os.getenv("WEB_COLLECTOR_RETRY_BACKOFF_SECONDS", "3,6,9").split(",")
)

# ── Bahamut collector (TW / JP / GL shared aggregation source) ───────────────
BAHAMUT_THREAD_URL = os.getenv(
    "BAHAMUT_THREAD_URL",
    "https://forum.gamer.com.tw/C.php?bsn=75028&snA=2034",
)
BAHAMUT_REQUEST_TIMEOUT_SECONDS = int(os.getenv("BAHAMUT_REQUEST_TIMEOUT_SECONDS", "30"))
BAHAMUT_JINA_READER_BASE_URL = os.getenv(
    "BAHAMUT_JINA_READER_BASE_URL", JINA_READER_BASE_URL
)
BAHAMUT_JINA_MAX_BODY_BYTES = int(
    os.getenv("BAHAMUT_JINA_MAX_BODY_BYTES", str(JINA_READER_MAX_BODY_BYTES))
)
BAHAMUT_FETCH_PROVIDER = os.getenv("BAHAMUT_FETCH_PROVIDER", "jina_reader").strip().lower()
ENABLE_BAHAMUT = env_flag("ENABLE_BAHAMUT", default=True)

# ── Facebook collector via FetchRSS (TW active source) ───────────────────────
FACEBOOK_FETCHRSS_FEED_URL = os.getenv("FACEBOOK_FETCHRSS_FEED_URL", "")
FACEBOOK_REQUEST_TIMEOUT_SECONDS = float(os.getenv("FACEBOOK_REQUEST_TIMEOUT_SECONDS", "30"))
FACEBOOK_COLD_START_LIMIT = int(os.getenv("FACEBOOK_COLD_START_LIMIT", "5"))
FACEBOOK_ACCOUNT_LABEL = os.getenv("FACEBOOK_ACCOUNT_LABEL", "Reverse1999_TW_Facebook")
FACEBOOK_MIN_ITEMS_HEALTHY = int(os.getenv("FACEBOOK_MIN_ITEMS_HEALTHY", "1"))
ENABLE_FACEBOOK = env_flag("ENABLE_FACEBOOK", default=True)

# ── Wikiru JP collector (JP active source) ───────────────────────────────────
WIKIRU_PAGE_URL = os.getenv(
    "WIKIRU_PAGE_URL",
    "https://reverse1999.wikiru.jp/?%E4%BA%A4%E6%8F%9B%E3%82%B3%E3%83%BC%E3%83%89",
)
WIKIRU_REQUEST_TIMEOUT_SECONDS = float(os.getenv("WIKIRU_REQUEST_TIMEOUT_SECONDS", "30"))
ENABLE_WIKIRU = env_flag("ENABLE_WIKIRU", default=True)

# ── Reddit GL collector via Arctic Shift JSON / Atom RSS (GL active source) ──
REDDIT_FEED_URLS = [
    u.strip()
    for u in os.getenv(
        "REDDIT_FEED_URLS",
        "https://arctic-shift.photon-reddit.com/api/posts/search?subreddit=Reverse1999Codes&limit=15&sort=desc",
    ).split(",")
    if u.strip()
]
REDDIT_REQUEST_TIMEOUT_SECONDS = float(os.getenv("REDDIT_REQUEST_TIMEOUT_SECONDS", "30"))
REDDIT_COLD_START_LIMIT = int(os.getenv("REDDIT_COLD_START_LIMIT", "15"))
REDDIT_USER_AGENT = os.getenv(
    "REDDIT_USER_AGENT",
    "r1999-code-bot/2.0 (public Reverse: 1999 code tracker)",
)
ENABLE_REDDIT = env_flag("ENABLE_REDDIT", default=True)

# ── Startup build identity ───────────────────────────────────────────────────
R1999_RELEASE_VERSION = os.getenv("R1999_RELEASE_VERSION", "unknown")
R1999_GIT_COMMIT = os.getenv("R1999_GIT_COMMIT", "unknown")
R1999_BUILD_TIMESTAMP = os.getenv("R1999_BUILD_TIMESTAMP", "unknown")

# ── Raw data retention ────────────────────────────────────────────────────────
RAW_JSON_RETENTION_DAYS = int(os.getenv("RAW_JSON_RETENTION_DAYS", "14"))
RAW_JSON_RETENTION_MAX_ROWS = int(os.getenv("RAW_JSON_RETENTION_MAX_ROWS", "500"))
LLM_ATTEMPT_RETENTION_DAYS = int(os.getenv("LLM_ATTEMPT_RETENTION_DAYS", "7"))
CHECKPOINT_SNIPPET_MAX_CHARS = int(os.getenv("CHECKPOINT_SNIPPET_MAX_CHARS", "160"))
RAW_PAYLOAD_EXCERPT_MAX_CHARS = int(os.getenv("RAW_PAYLOAD_EXCERPT_MAX_CHARS", "1024"))

# ── LLM batching & timeout ─────────────────────────────────────────────────────
LLM_PRIMARY_BASE_URL = os.getenv("LLM_PRIMARY_BASE_URL", "")
LLM_PRIMARY_API_KEY = os.getenv("LLM_PRIMARY_API" + "_KEY", "")
LLM_PRIMARY_MODEL = os.getenv("LLM_PRIMARY_MODEL", "")
LLM_FALLBACK_BASE_URL = os.getenv("LLM_FALLBACK_BASE_URL", "")
LLM_FALLBACK_API_KEY = os.getenv("LLM_FALLBACK_API" + "_KEY", "")
LLM_FALLBACK_MODEL = os.getenv("LLM_FALLBACK_MODEL", "")
LLM_MAX_INPUT_TOKENS = int(os.getenv("LLM_MAX_INPUT" + "_TOKENS", "20000"))
LLM_MAX_OUTPUT_TOKENS = int(os.getenv("LLM_MAX_OUTPUT_TOKENS", "8192"))
LLM_BATCH_TARGET_TOKENS = int(os.getenv("LLM_BATCH_TARGET" + "_TOKENS", "16000"))
LLM_BATCH_MAX_POSTS = int(os.getenv("LLM_BATCH_MAX_POSTS", "12"))
LLM_PROMPT_TOKEN_CHAR_RATIO = float(os.getenv("LLM_PROMPT_TOKEN" + "_CHAR_RATIO", "0.5"))
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "300"))
LLM_RETRY_ATTEMPTS = int(os.getenv("LLM_RETRY_ATTEMPTS", "3"))
LLM_RETRY_BACKOFF_SECONDS = float(os.getenv("LLM_RETRY_BACKOFF_SECONDS", "5"))
LLM_RETRY_MIN_INTERVAL_SECONDS = float(
    os.getenv("LLM_RETRY_MIN_INTERVAL_SECONDS", "60")
)
LLM_FAIL_ALARM_THRESHOLD = int(os.getenv("LLM_FAIL_ALARM_THRESHOLD", "3"))
IMAGE_DOWNLOAD_TIMEOUT_SECONDS = float(os.getenv("IMAGE_DOWNLOAD_TIMEOUT_SECONDS", "15"))
IMAGE_DOWNLOAD_MAX_BYTES = int(os.getenv("IMAGE_DOWNLOAD_MAX_BYTES", "5242880"))

# ── Publisher limits ──────────────────────────────────────────────────────────
PUBLISH_DRY_RUN = os.getenv("PUBLISH_DRY_RUN", "true").lower() != "false"
PUBLISH_MIN_INTERVAL_SECONDS = int(os.getenv("PUBLISH_MIN_INTERVAL_SECONDS", "900"))
PUBLISH_MAX_PER_HOUR = int(os.getenv("PUBLISH_MAX_PER_HOUR", "4"))
PUBLISH_MAX_BATCHES_PER_CYCLE = int(os.getenv("PUBLISH_MAX_BATCHES_PER_CYCLE", "1"))
PUBLISH_HASHTAG_SETS = [
    ["#Reverse1999", "#R1999Codes"],
    ["#リバース1999", "#R1999Codes"],
    ["#重返未來1999", "#R1999Codes"],
    ["#Reverse1999", "#リバース1999", "#重返未來1999"],
]

# ── Bluesky publisher ─────────────────────────────────────────────────────────
BLUESKY_HANDLE = os.getenv("BLUESKY_HANDLE", "")
BLUESKY_APP_PASSWORD = os.getenv("BLUESKY_APP_PASSWORD", "")
BLUESKY_SERVICE_URL = os.getenv("BLUESKY_SERVICE_URL", "https://bsky.social")
BLUESKY_POST_TIMEOUT_SECONDS = float(os.getenv("BLUESKY_POST_TIMEOUT_SECONDS", "30"))

# ── Cycle timing ─────────────────────────────────────────────────────────────
CYCLE_INTERVAL_HOURS = int(os.getenv("CYCLE_INTERVAL_HOURS", "6"))

# ── Coarse filter thresholds ───────────────────────────────────────────────────
COARSE_FILTER_SCORE_PASS = int(os.getenv("COARSE_FILTER_SCORE_PASS", "3"))
COARSE_FILTER_SCORE_HOLD = int(os.getenv("COARSE_FILTER_SCORE_HOLD", "1"))

# ── Server tag mapping for display ────────────────────────────────────────────
SERVER_TAGS = {
    "GL": {"hashtag": "#R1999Global", "label": "Global"},
    "JP": {"hashtag": "#R1999JP", "label": "JP"},
    "TW": {"hashtag": "#R1999TW", "label": "TW"},
    "EN": {"hashtag": "#R1999Global", "label": "Global"},
}
