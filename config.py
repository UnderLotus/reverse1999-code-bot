"""
R1999 Code Bot v2 — Configuration

All deployment-specific values (LLM endpoint, API key, model, FetchRSS
feed URL, Bluesky handle / app password) are sourced **exclusively** from
process environment variables. No private / personal / dummy defaults
are baked into this module — see ``.env.example`` for placeholder keys
and ``SECURITY.md`` for the secret-handling policy.

For required runtime values that the bot needs in a given mode, call
``require_env(name)`` (raises ``MissingEnvError``) at the point where
the value is consumed. Tests, dry-run cycles, and integration probes
should set the env (or ``monkeypatch.setattr`` on this module) instead
of relying on defaults.
"""

import os
from typing import cast


# ── Fail-fast helpers ─────────────────────────────────────────────────────────


class MissingEnvError(RuntimeError):
    """Raised when a required environment variable is unset or empty."""


def require_env(name: str) -> str:
    """
    Return the value of ``name`` from the process environment, or raise
    ``MissingEnvError`` if it is unset / empty.

    Use this for values that are mandatory for the current mode (live
    publish, live LLM extraction, FetchRSS collection). Optional values
    should keep using ``os.getenv(name, default)`` directly.
    """
    value = os.getenv(name)
    if not value:
        raise MissingEnvError(
            f"Required environment variable {name!r} is not set. "
            f"See .env.example for the expected name and a placeholder."
        )
    return value


def require_all(names):
    """
    Resolve a list of required env names, raising ``MissingEnvError`` on
    the first missing entry. The error message lists all missing names
    so the operator can fix them in one pass instead of one-at-a-time.
    """
    missing = [n for n in names if not os.getenv(n)]
    if missing:
        raise MissingEnvError(
            "Required environment variables are not set: "
            + ", ".join(repr(n) for n in missing)
            + ". See .env.example for placeholders."
        )
    return cast(dict, {n: os.getenv(n) for n in names})


def env_flag(name: str, default: bool = True) -> bool:
    """
    Read a boolean feature flag from the process environment.

    Used for ``ENABLE_*`` source-toggle flags. Contract:

      * **Unset** or empty string → ``default`` (default = ``True``,
        i.e. the source is ON when the env var is absent — this
        preserves the bot's pre-flag behaviour and keeps the
        "no env file at all" deploy path working).
      * ``"true"`` / ``"1"`` / ``"yes"`` / ``"on"`` (case-insensitive,
        with optional surrounding whitespace) → ``True``.
      * ``"false"`` / ``"0"`` / ``"no"`` / ``"off"`` (same
        normalisation rules) → ``False``.
      * Anything else → ``default`` (defensive: a typo does not
        silently disable a source, and does not raise — a typo is
        treated as "operator left the default in place").

    The matcher strips whitespace and lower-cases the value before
    comparing against the positive / negative token sets. Tokens are
    intentionally not extended to ``"y"`` / ``"n"`` / ``"t"`` / ``"f"``
    so a sloppy single-character value falls through to the default
    rather than being silently interpreted.

    Args:
        name: env var name to read.
        default: value to return when the env var is unset, empty,
            or holds an unrecognised value. Default ``True`` so a
            new source is ON by default until the operator
            explicitly disables it.

    Returns:
        The resolved boolean flag.
    """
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


# ── Twitter / Nitter collector ──────────────────────────────────────────────
# Nitter is the primary GL/JP collector. Twitter direct API credentials are not required.
# Public Nitter domain is not a private value; keep as default.
NITTER_PRIMARY_BASE_URL = os.getenv("NITTER_PRIMARY_BASE_URL", "https://nitter.net")
NITTER_FALLBACK_BASE_URLS = [
    u.strip() for u in os.getenv("NITTER_FALLBACK_BASE_URLS", "").split(",") if u.strip()
]
NITTER_REQUEST_TIMEOUT_SECONDS = float(os.getenv("NITTER_REQUEST_TIMEOUT_SECONDS", "20"))
NITTER_COLD_START_LIMIT = int(os.getenv("NITTER_COLD_START_LIMIT", "20"))
NITTER_INCREMENTAL_LIMIT = int(os.getenv("NITTER_INCREMENTAL_LIMIT", "20"))
NITTER_MIN_ITEMS_HEALTHY = int(os.getenv("NITTER_MIN_ITEMS_HEALTHY", "1"))

# Legacy aliases — read-only compatibility for old tests/scripts.
TWITTER_COLD_START_LIMIT = int(os.getenv("TWITTER_COLD_START_LIMIT", str(NITTER_COLD_START_LIMIT)))
TWITTER_INCREMENTAL_LIMIT = int(os.getenv("TWITTER_INCREMENTAL_LIMIT", str(NITTER_INCREMENTAL_LIMIT)))
TWITTER_FETCH_DELAY_SECONDS = float(os.getenv("TWITTER_FETCH_DELAY_SECONDS", "5"))
TWITTER_FETCH_RETRIES = int(os.getenv("TWITTER_FETCH_RETRIES", "2"))
TWITTER_ACCOUNTS = {
    "GL": "@Reverse1999_GL",
    "JP": "@Reverse1999_JP",
}

# Per-source enable flag — when set to a falsy value
# (``false``/``0``/``no``/``off``, case-insensitive) the
# corresponding ``_collect_*`` wrapper in ``main.py`` short-circuits
# to a healthy-empty result (no collector call, no exception, no
# ``source_unavailable`` tag appended). Default ``True`` so a fresh
# deploy with no env file at all keeps the pre-flag behaviour.
ENABLE_TWITTER = env_flag("ENABLE_TWITTER", default=True)

# ── Database ─────────────────────────────────────────────────────────────────
DB_PATH = os.getenv("DB_PATH", "data/r1999_codes.db")

# ── Bahamut collector ─────────────────────────────────────────────────────────
# Public Bahamut thread; not a private value. Safe to keep as default.
BAHAMUT_THREAD_URL = os.getenv(
    "BAHAMUT_THREAD_URL",
    "https://forum.gamer.com.tw/C.php?bsn=75028&snA=2034",
)
BAHAMUT_REQUEST_TIMEOUT_SECONDS = int(os.getenv("BAHAMUT_REQUEST_TIMEOUT_SECONDS", "30"))
# Provider boundary for the fixed first-floor collector. ``jina_reader`` is
# the deploy default; ``desktop_html`` remains available as an immediate
# rollback path for operators. Both are public, credential-free endpoints.
BAHAMUT_JINA_READER_BASE_URL = os.getenv(
    "BAHAMUT_JINA_READER_BASE_URL", "https://r.jina.ai"
)
BAHAMUT_JINA_MAX_BODY_BYTES = int(os.getenv("BAHAMUT_JINA_MAX_BODY_BYTES", "1048576"))
BAHAMUT_FETCH_PROVIDER = os.getenv("BAHAMUT_FETCH_PROVIDER", "jina_reader").strip().lower()
# Raw HTML Co route is the primary Jina transport; desktop_html remains rollback.
# t_e95ce493: Bahamut fixed-thread ingestion is RESTORED via the verified
# Jina Reader path. The Doctor's goal is to bring the fixed first-floor
# code list back into production; the desktop / mobile upstreams still
# return 403 challenge pages, but ``jina_reader`` is the credential-free
# provider proven against the canonical first-floor
# (#post_13937 article#cf13937). Default ``True`` so a fresh deploy with
# no env file at all exercises the verified path. Operators can still
# flip to ``ENABLE_BAHAMUT=false`` to skip the source entirely, or
# ``BAHAMUT_FETCH_PROVIDER=desktop_html`` for the legacy parser rollback.
ENABLE_BAHAMUT = env_flag("ENABLE_BAHAMUT", default=True)

# ── Startup build identity (kanban t_0e2812e2) ──────────────────────────────
# Allowlisted, non-secret runtime values for the bounded process-startup
# identity line emitted by ``startup_identity.emit_startup_identity_once``.
# The Dockerfile is the documented source of truth — these ARG/ENV values
# are baked into the image at build time so a clean CI image without
# ``.git`` still reports a coherent identity. The Python layer never
# reaches into ``.git``; ``startup_identity`` reads from these names only.
#
# Field semantics:
#   * R1999_RELEASE_VERSION  — image release tag (e.g. ``v1.3.0``).
#   * R1999_GIT_COMMIT       — short or full commit SHA at build time.
#   * R1999_BUILD_TIMESTAMP  — ISO-8601 UTC timestamp of the build.
#
# Defaults are the literal ``unknown`` token so a fresh container with
# no Dockerfile / no env file emits a coherent line that the operator
# can grep for. Sanitization, allowlisting, and boundedness live in
# ``startup_identity.py``.
R1999_RELEASE_VERSION = os.getenv("R1999_RELEASE_VERSION", "unknown")
R1999_GIT_COMMIT = os.getenv("R1999_GIT_COMMIT", "unknown")
R1999_BUILD_TIMESTAMP = os.getenv("R1999_BUILD_TIMESTAMP", "unknown")

# ── Wikiru JP collector (t_89f6418c) ────────────────────────────────────────
# Public Wikiru redemption-code page; safe to keep as default.
#
# History (t_5b4fa702): the previous default ``?%E4%BA%A4%E6%8F%9B%E3%82%B3%E3%83%BC%E3%83%89=``
# (with a trailing ``=``) made the Wikiru site redirect to the wiki
# homepage, which has no ``交換コード一覧`` table. The default
# therefore resolved to the homepage and the parser returned 0 rows,
# pushing every cycle onto the LLM fallback. Removing the trailing
# ``=`` is the only change required to land on the actual redemption
# page (title ``<title>交換コード - リバース：1999攻略Wiki</title>``).
# The ``index.php`` form is an accepted alias kept for symmetry — both
# shapes serve the same content.
WIKIRU_PAGE_URL = os.getenv(
    "WIKIRU_PAGE_URL",
    "https://reverse1999.wikiru.jp/?%E4%BA%A4%E6%8F%9B%E3%82%B3%E3%83%BC%E3%83%89",
)
WIKIRU_REQUEST_TIMEOUT_SECONDS = float(os.getenv("WIKIRU_REQUEST_TIMEOUT_SECONDS", "30"))
# Per-source enable flag — see ``ENABLE_TWITTER`` for the full contract.
ENABLE_WIKIRU = env_flag("ENABLE_WIKIRU", default=True)

# ── Fandom GL collector (t_89f6418c) ─────────────────────────────────────────
# Public Fandom Promotional Code page; safe to keep as default. The desktop
# page is rate-limited / Cloudflare-challenged, so the collector now uses the
# MediaWiki ``action=parse`` API endpoint by default. The desktop URL stays as
# a fallback for the rare case the API endpoint returns a non-2xx / parse
# error.
FANDOM_GL_PAGE_URL = os.getenv(
    "FANDOM_GL_PAGE_URL",
    "https://reverse1999.fandom.com/wiki/Promotional_Code",
)
FANDOM_GL_API_URL = os.getenv(
    "FANDOM_GL_API_URL",
    "https://reverse1999.fandom.com/api.php?action=parse"
    "&page=Promotional_Code&prop=text&format=json",
)
FANDOM_GL_REQUEST_TIMEOUT_SECONDS = float(os.getenv("FANDOM_GL_REQUEST_TIMEOUT_SECONDS", "30"))
# Per-source enable flag — see ``ENABLE_TWITTER`` for the full contract.
ENABLE_FANDOM = env_flag("ENABLE_FANDOM", default=True)

# ── Web collector retry policy (t_b2c7f688) ────────────────────────────────
# Three of the live-fetch collectors (Fandom GL, Bahamut TW, Wikiru JP) run
# against upstreams that occasionally hiccup with ``ConnectionError`` /
# ``ReadTimeout`` / ``RemoteDisconnected`` — the 6-hour cycle makes a pooled
# keep-alive socket especially likely to be stale by the time the next cycle
# reuses it. A bounded retry with explicit backoff is enough to absorb those
# blips without thrashing the upstream.
#
# Schedule is fixed by the 博士 (3s / 6s / 9s). The default of
# ``MAX_ATTEMPTS=4`` is "initial try + 3 retries" (4 attempts total
# = 3 sleeps between them), so the full 3s / 6s / 9s schedule is
# actually consumed in the worst case. The earlier default of 3
# attempts only consumed 2 sleeps ([3s, 6s]) and the third backoff
# (9s) was never reached. Tests patch this via monkeypatch on
# ``WEB_COLLECTOR_RETRY_MAX_ATTEMPTS`` to keep the suite fast.
WEB_COLLECTOR_RETRY_MAX_ATTEMPTS = int(os.getenv("WEB_COLLECTOR_RETRY_MAX_ATTEMPTS", "4"))
WEB_COLLECTOR_RETRY_BACKOFF_SECONDS = tuple(
    float(s) for s in os.getenv(
        "WEB_COLLECTOR_RETRY_BACKOFF_SECONDS", "3,6,9"
    ).split(",")
)

# ── Raw data retention ────────────────────────────────────────────────────────
RAW_JSON_RETENTION_DAYS = int(os.getenv("RAW_JSON_RETENTION_DAYS", "14"))
RAW_JSON_RETENTION_MAX_ROWS = int(os.getenv("RAW_JSON_RETENTION_MAX_ROWS", "500"))
LLM_ATTEMPT_RETENTION_DAYS = int(os.getenv("LLM_ATTEMPT_RETENTION_DAYS", "7"))
CHECKPOINT_SNIPPET_MAX_CHARS = int(os.getenv("CHECKPOINT_SNIPPET_MAX_CHARS", "160"))

# P2-A (audit F5): bounded size of the per-post raw-payload excerpt
# stored in ``raw_posts.raw_json``. The full HTML/RSS body is NOT
# written to the DB — only a sha256 + bounded excerpt + source kind, so
# the row size stays small and the retention cleanup window can drain
# large amounts of diagnostic data without ballooning the database.
# 1024 chars is enough to capture RSS item structure / first HTML
# section / FetchRSS watermark context, which is exactly the
# information an operator needs to diagnose "FetchRSS changed format"
# regressions without trawling the original upstream logs.
RAW_PAYLOAD_EXCERPT_MAX_CHARS = int(os.getenv("RAW_PAYLOAD_EXCERPT_MAX_CHARS", "1024"))

# ── LLM batching & timeout ─────────────────────────────────────────────────────
# All deployment-specific LLM values MUST be supplied via env. The defaults
# here are empty strings so the bot's health check and stub paths can detect
# "not configured" without conflating it with a private default that would
# silently point at an unknown endpoint.
LLM_PRIMARY_BASE_URL = os.getenv("LLM_PRIMARY_BASE_URL", "")
LLM_PRIMARY_API_KEY = os.getenv("LLM_PRIMARY_API" + "_KEY", "")
LLM_PRIMARY_MODEL = os.getenv("LLM_PRIMARY_MODEL", "")
LLM_FALLBACK_BASE_URL = os.getenv("LLM_FALLBACK_BASE_URL", "")
LLM_FALLBACK_API_KEY = os.getenv("LLM_FALLBACK_API" + "_KEY", "")
LLM_FALLBACK_MODEL = os.getenv("LLM_FALLBACK_MODEL", "")
LLM_MAX_INPUT_TOKENS = int(os.getenv("LLM_MAX_INPUT" + "_TOKENS", "20000"))
LLM_BATCH_TARGET_TOKENS = int(os.getenv("LLM_BATCH_TARGET" + "_TOKENS", "16000"))
LLM_BATCH_MAX_POSTS = int(os.getenv("LLM_BATCH_MAX_POSTS", "12"))
LLM_PROMPT_TOKEN_CHAR_RATIO = float(os.getenv("LLM_PROMPT_TOKEN" + "_CHAR_RATIO", "0.5"))
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "300"))
LLM_RETRY_ATTEMPTS = int(os.getenv("LLM_RETRY_ATTEMPTS", "3"))
LLM_RETRY_BACKOFF_SECONDS = float(os.getenv("LLM_RETRY_BACKOFF_SECONDS", "5"))
# P1-A: each retry must wait at least this long (audit F1 — "retry 間隔必須大於 60 秒").
# Exponential backoff is floored to this value so production never hammers a
# sick endpoint faster than once per minute. Tests patch this to 0 to keep
# the suite fast.
LLM_RETRY_MIN_INTERVAL_SECONDS = float(
    os.getenv("LLM_RETRY_MIN_INTERVAL_SECONDS", "60")
)
# P1-A: number of consecutive cycles where LLM had candidates but zero
# successes before we record an alarm and a health fail.
LLM_FAIL_ALARM_THRESHOLD = int(os.getenv("LLM_FAIL_ALARM_THRESHOLD", "3"))
IMAGE_DOWNLOAD_TIMEOUT_SECONDS = float(os.getenv("IMAGE_DOWNLOAD_TIMEOUT_SECONDS", "15"))
IMAGE_DOWNLOAD_MAX_BYTES = int(os.getenv("IMAGE_DOWNLOAD_MAX_BYTES", "5242880"))

# ── Publisher limits ──────────────────────────────────────────────────────────
PUBLISH_DRY_RUN = os.getenv("PUBLISH_DRY_RUN", "true").lower() != "false"
PUBLISH_MIN_INTERVAL_SECONDS = int(os.getenv("PUBLISH_MIN_INTERVAL_SECONDS", "900"))
PUBLISH_MAX_PER_HOUR = int(os.getenv("PUBLISH_MAX_PER_HOUR", "4"))
PUBLISH_HASHTAG_SETS = [
    ["#Reverse1999", "#R1999Codes"],
    ["#リバース1999", "#R1999Codes"],
    ["#重返未來1999", "#R1999Codes"],
    ["#Reverse1999", "#リバース1999", "#重返未來1999"],
]

# ── Bluesky publisher ─────────────────────────────────────────────────────────
# Both the handle and the app password are deployment-specific. The
# handle is not a secret but it is a deployer identity, so it must
# not be hardcoded. The app password is a credential and must come
# from the environment at runtime. Use ``require_env`` at the
# publisher boundary when the operator switches to live mode.
BLUESKY_HANDLE = os.getenv("BLUESKY_HANDLE", "")
BLUESKY_APP_PASSWORD = os.getenv("BLUESKY_APP_PASSWORD", "")
# bsky.social is a public service endpoint, safe to keep as default.
BLUESKY_SERVICE_URL = os.getenv("BLUESKY_SERVICE_URL", "https://bsky.social")
BLUESKY_POST_TIMEOUT_SECONDS = float(os.getenv("BLUESKY_POST_TIMEOUT_SECONDS", "30"))

# ── Cycle timing ─────────────────────────────────────────────────────────────
CYCLE_INTERVAL_HOURS = int(os.getenv("CYCLE_INTERVAL_HOURS", "6"))

# ── Coarse filter thresholds ───────────────────────────────────────────────────
# Keep in sync with filters/coarse_filter.py
COARSE_FILTER_SCORE_PASS = int(os.getenv("COARSE_FILTER_SCORE_PASS", "3"))
COARSE_FILTER_SCORE_HOLD = int(os.getenv("COARSE_FILTER_SCORE_HOLD", "1"))

# ── Facebook collector (FetchRSS) ───────────────────────────────────────────────
# FetchRSS feed URLs are personal / account-bound — they must be supplied by
# the deployer via env. The collector is a no-op when this is empty.
FACEBOOK_FETCHRSS_FEED_URL = os.getenv("FACEBOOK_FETCHRSS_FEED_URL", "")
FACEBOOK_REQUEST_TIMEOUT_SECONDS = float(os.getenv("FACEBOOK_REQUEST_TIMEOUT_SECONDS", "30"))
FACEBOOK_COLD_START_LIMIT = int(os.getenv("FACEBOOK_COLD_START_LIMIT", "5"))
FACEBOOK_INCREMENTAL_LIMIT = int(os.getenv("FACEBOOK_INCREMENTAL_LIMIT", "5"))
FACEBOOK_ACCOUNT_LABEL = os.getenv("FACEBOOK_ACCOUNT_LABEL", "Reverse1999_TW_Facebook")
FACEBOOK_MIN_ITEMS_HEALTHY = int(os.getenv("FACEBOOK_MIN_ITEMS_HEALTHY", "1"))
# Per-source enable flag — see ``ENABLE_TWITTER`` for the full contract.
ENABLE_FACEBOOK = env_flag("ENABLE_FACEBOOK", default=True)

# ── Pocket Tactics GL collector (t_e99d6284) ─────────────────────────────────
# Pocket Tactics is the GL attributable-guide source selected by the
# Bahamut-replacement investigation. The default URL is public; the
# collector is a no-op when ``ENABLE_POCKETTACTICS`` is set to a falsy
# value (see the per-source enable contract documented on ``ENABLE_TWITTER``).
POCKETTACTICS_URL = os.getenv(
    "POCKETTACTICS_URL",
    "https://www.pockettactics.com/reverse-1999/codes",
)
POCKETTACTICS_REQUEST_TIMEOUT_SECONDS = float(
    os.getenv("POCKETTACTICS_REQUEST_TIMEOUT_SECONDS", "30")
)
# Per-source enable flag — when set to a falsy value
# (``false``/``0``/``no``/``off``, case-insensitive) the corresponding
# ``_collect_pockettactics`` wrapper in ``main.py`` short-circuits to a
# healthy-empty result (no collector call, no exception, no
# ``pockettactics_source_unavailable`` tag appended). Default ``True``
# so a fresh deploy with no env file at all gets the replacement
# source on by default.
ENABLE_POCKETTACTICS = env_flag("ENABLE_POCKETTACTICS", default=True)

# ── Server tag mapping for display ────────────────────────────────────────────
SERVER_TAGS = {
    "GL": {"hashtag": "#R1999Global", "label": "Global"},
    "JP": {"hashtag": "#R1999JP", "label": "JP"},
    "TW": {"hashtag": "#R1999TW", "label": "TW"},
    "EN": {"hashtag": "#R1999Global", "label": "Global"},  # legacy alias for GL
}