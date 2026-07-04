"""
R1999 Code Bot v2 — Bahamut forum collector (TW server source).

The Bahamut source is the SeSe-maintained redeem-code aggregation thread.
Only the first floor of that fixed thread is collected; reply floors and board
listings are intentionally ignored.

Returned post schema matches TwitterCollector:
    id, text, created_at, has_image, is_retweet, url,
    account, server, platform, [media_urls]

For Bahamut first-floor mixed-server posts, the collector now splits the content
into TW / JP / GL synthetic posts BEFORE sending to the LLM, using newline-
preserving section text and flexible heading anchors.  Each synthetic post
carries the parent's content SHA256 as source_parent_hash for traceability.
"""

import hashlib
import logging
import re
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup

import config
from collectors.retry import (
    TRANSIENT_EXCEPTIONS,
    fetch_with_retry,
)

logger = logging.getLogger(__name__)

# Rotating user-agents to reduce chance of being blocked
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
]

# Fixed SeSe redeem-code aggregation thread.
REDEEM_CODE_THREAD = config.BAHAMUT_THREAD_URL
THREAD_TITLE = "兌換碼集中串"


# ── Section splitter for Bahamut first-floor mixed-server posts ─────────────────

# Flexible regex anchors: allow any whitespace (including newlines) between
# individual characters so both the compact form (台服更新日) and the newline-
# split form (台\n服\n更新日) are matched reliably.

_ORDERED_SERVERS = ["TW", "JP", "GL"]


def _make_flex_pattern(chars: str) -> re.Pattern:
    """Build a regex that matches `chars` with optional whitespace/newlines between characters."""
    # Allow \s (which covers \n, \t, space) between each character
    pattern = "".join(re.escape(c) + r"[\s\n]*" for c in chars)
    return re.compile(pattern, re.UNICODE)


_ANCHOR_PATTERNS: dict[str, re.Pattern] = {
    "TW": _make_flex_pattern("台服更新日"),
    "JP": _make_flex_pattern("日服更新日"),
    "GL": _make_flex_pattern("國際服更新日"),
}


def split_bahamut_sections(
    nl_text: str,
    compact_text: str,
    parent_hash: str,
) -> tuple[list[dict], list[str]]:
    """
    Split a Bahamut first-floor post into TW / JP / GL synthetic posts.

    Uses newline-preserving text and flexible heading regex to handle both the
    compact form and the newline-split form of section anchors.

    Args:
        nl_text:       body.get_text("\\n", strip=True) — preserves list boundaries.
        compact_text:   body.get_text(strip=True) — used only for checkpoint hash.
        parent_hash:    SHA256 of the compact text (used for IDs and traceability).

    Returns:
        (synthetic_posts, warnings):
          synthetic_posts: list of 1–3 post dicts (one per found section).
          warnings:        list of human-readable strings for fallback events.
    """
    warnings: list[str] = []

    # Try flexible anchor split
    # B3: use finditer to detect duplicates (any server with != 1 match → fallback)
    anchor_matches: dict[str, list[tuple[int, int]]] = {}  # server -> list of (start,end)
    for server, pattern in _ANCHOR_PATTERNS.items():
        matches = list(pattern.finditer(nl_text))
        if matches:
            anchor_matches[server] = [(m.start(), m.end()) for m in matches]
        else:
            warnings.append(f"anchor_not_found:{server}")

    # B3: any server with duplicate anchors → fallback
    for server, positions_list in anchor_matches.items():
        if len(positions_list) != 1:
            warnings.append(f"duplicate_anchor:{server}")
            fallback_id = f"bh_{parent_hash[:12]}_fallback"
            warnings.append(
                f"fallback_full_post:duplicate_anchor={server},"
                f"matches={len(positions_list)}"
            )
            post = _build_synthetic_post(
                server="TW",
                section_text=nl_text,
                parent_hash=parent_hash,
                fallback_id=fallback_id,
                thread_url="",
                account="",
                created_at="",
                has_image=False,
                media_urls=[],
            )
            return [post], warnings

    # Build positions dict from the single match per server
    positions: dict[str, tuple[int, int]] = {
        server: matches[0] for server, matches in anchor_matches.items()
    }

    # Require ordered anchors to be present and in order for a valid split
    ordered_present = [s for s in _ORDERED_SERVERS if s in positions]
    in_order = all(
        positions[ordered_present[i]][1] <= positions[ordered_present[i + 1]][0]
        for i in range(len(ordered_present) - 1)
    )

    # B2: fallback unless ALL 3 anchors are present and in order
    if len(ordered_present) != len(_ORDERED_SERVERS) or not in_order:
        # Fallback: treat whole post as a single section
        fallback_id = f"bh_{parent_hash[:12]}_fallback"
        warnings.append(
            f"fallback_full_post:ordered_present={ordered_present},"
            f"in_order={in_order}"
        )
        post = _build_synthetic_post(
            server="TW",
            section_text=nl_text,
            parent_hash=parent_hash,
            fallback_id=fallback_id,
            thread_url="",
            account="",
            created_at="",
            has_image=False,
            media_urls=[],
        )
        return [post], warnings

    # Build sections from anchor positions
    sections: list[dict] = []
    for i, server in enumerate(ordered_present):
        start = positions[server][1]  # after the anchor match
        if i + 1 < len(ordered_present):
            end = positions[ordered_present[i + 1]][0]  # before next anchor
        else:
            end = len(nl_text)
        section_text = nl_text[start:end].strip()
        if not section_text:
            warnings.append(f"empty_section:{server}")
            continue
        sections.append(
            _build_synthetic_post(
                server=server,
                section_text=section_text,
                parent_hash=parent_hash,
                fallback_id=None,
                thread_url="",
                account="",
                created_at="",
                has_image=False,
                media_urls=[],
            )
        )

    # Check for duplicate servers (shouldn't happen but guard against)
    seen_servers = set()
    deduped: list[dict] = []
    for sec in sections:
        if sec["server"] not in seen_servers:
            seen_servers.add(sec["server"])
            deduped.append(sec)
        else:
            warnings.append(f"duplicate_section:{sec['server']}")

    return deduped, warnings


def _build_synthetic_post(
    server: str,
    section_text: str,
    parent_hash: str,
    fallback_id: str | None,
    thread_url: str,
    account: str,
    created_at: str,
    has_image: bool,
    media_urls: list[str],
) -> dict:
    """Build a single synthetic post dict for one server section."""
    suffix = fallback_id.split("_")[-1] if fallback_id else server.lower()
    post_id = f"bh_{parent_hash[:12]}_{suffix}"
    content_sha = _text_sha256(section_text)

    return {
        "id": post_id,
        "text": section_text,  # newline-preserving section text for LLM
        "content_sha256": content_sha,
        "created_at": created_at,
        "has_image": has_image,
        "is_retweet": False,
        "url": thread_url,
        "account": account,
        "server": server,
        "platform": "bahamut",
        "media_urls": media_urls,
        "source_parent_hash": parent_hash,
    }


def _validate_codes_in_section(section_text: str, codes: list[str]) -> list[str]:
    """
    Validate that each code is a genuine substring of section_text.

    Rejects:
      - placeholder-like strings (<code text>, ...)
      - codes containing '/'
      - codes not found verbatim in section_text
    """
    valid = []
    for code in codes:
        code_str = str(code).strip()
        if not code_str:
            continue
        # Reject obvious placeholders
        if re.match(r"^<[^>]+>$", code_str) or code_str == "...":
            continue
        # Reject codes containing '/'
        if "/" in code_str:
            continue
        # Must be a verbatim substring
        if code_str not in section_text:
            continue
        valid.append(code_str)
    return valid


def _text_sha256(text: str) -> str:
    """Return the full SHA256 hex digest for post content."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _request_headers(user_agent: str) -> dict:
    """Build the request header set.

    ``Connection: close`` is the stale-keep-alive fix (P1b): we
    never rely on a pooled connection surviving a 6-hour cycle.
    See ``fandom_collector._request_headers`` for the same pattern
    with the full rationale.
    """
    return {
        "User-Agent": user_agent,
        "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
        "Accept": "text/html,application/xhtml+xml",
        "Connection": "close",
    }


def _open_session(user_agent: str) -> requests.Session:
    """Open a fresh ``requests.Session`` for a single fetch (P1b).

    See ``fandom_collector._open_session`` for the rationale (6-hour
    cycle, stale pooled connection → ``RemoteDisconnected``).
    """
    s = requests.Session()
    s.headers.update(_request_headers(user_agent))
    return s


def _content_hash(text: str) -> str:
    """Generate a stable post_id from content text."""
    return "bh_" + _text_sha256(text)[:12]


def _extract_created_at(header) -> tuple[str, str]:
    """
    Extract timestamp from a Bahamut post header.

    Returns:
        (created_at_iso, timestamp_source) — created_at_iso is UTC ISO string,
        timestamp_source is 'post_mtime' or 'fetched_at'.
    """
    time_elem = header.find("a", class_="edittime") if header else None
    if time_elem:
        ts = time_elem.get("data-mtime")
        ts_str = str(ts) if ts else ""
        if ts_str:
            try:
                dt = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
                created_at = dt.replace(tzinfo=timezone.utc).isoformat()
                return created_at, "post_mtime"
            except ValueError:
                pass

    fetched = datetime.now(timezone.utc).isoformat()
    return fetched, "fetched_at"


def _checkpoint_hash(checkpoint: dict | None) -> str | None:
    """Read the Bahamut content-hash checkpoint from current or legacy shapes."""
    if not checkpoint:
        return None
    if checkpoint.get("last_seen_text_sha256"):
        return str(checkpoint["last_seen_text_sha256"])
    # Compatibility with older nested callers that passed {"tw": {...}}.
    nested = checkpoint.get("tw") or checkpoint.get("TW")
    if isinstance(nested, dict) and nested.get("last_seen_text_sha256"):
        return str(nested["last_seen_text_sha256"])
    return None


class BahamutCollector:
    """Scrape the fixed Bahamut SeSe first-floor redeem-code list."""

    def __init__(self):
        # NOTE: we deliberately do NOT cache a long-lived
        # ``requests.Session`` here. See ``FandomCollector.__init__``
        # and ``fandom_collector._open_session`` for the rationale
        # (6-hour cycle, stale pooled connection → ``RemoteDisconnected``).
        self._ua_index = 0
        self._timeout = config.BAHAMUT_REQUEST_TIMEOUT_SECONDS

    def _next_user_agent(self) -> str:
        ua = USER_AGENTS[self._ua_index]
        self._ua_index = (self._ua_index + 1) % len(USER_AGENTS)
        return ua

    def _fetch_thread_html(self) -> str:
        """Fetch the SeSe main-floor HTML, with retry + fresh session.

        Wrapped in ``fetch_with_retry`` so transient network errors
        (``ConnectionError`` / ``ReadTimeout`` / ``RemoteDisconnected``)
        get the (3s, 6s, 9s) backoff (P1a). Per the task spec, all
        non-2xx HTTP responses are permanent failures — even 5xx /
        429. They propagate immediately as hard fails so the operator
        sees the issue in the next Telegram alert.
        A fresh ``requests.Session`` is opened per attempt so a
        pooled keep-alive socket from the previous cycle is never
        reused (P1b). The collector only ever fetches the canonical
        thread URL — never the legacy ``&last=1`` tail page (see
        ``test_fetch_recent_posts_never_requests_last1_url``).
        """
        ua = self._next_user_agent()

        def attempt() -> str:
            session = _open_session(ua)
            try:
                resp = session.get(REDEEM_CODE_THREAD, timeout=self._timeout)
            finally:
                session.close()
            # Per the task spec, all non-2xx HTTP responses are
            # treated as permanent failures — even 5xx / 429. We
            # deliberately raise without ``response=`` so the retry
            # helper sees ``status=None`` and goes straight to its
            # permanent branch.
            if resp.status_code != 200:
                raise requests.HTTPError(
                    f"Bahamut thread returned status {resp.status_code}"
                )
            return resp.text

        return fetch_with_retry(attempt, label="bahamut_thread")

    def fetch_recent_posts(
        self, checkpoint: dict | None = None
    ) -> tuple[list[dict], dict | None]:
        """
        Fetch the SeSe main-floor code list from Bahamut.

        Every cycle re-fetches the fixed thread because the first floor is edited
        in place. The checkpoint is the first floor's full SHA256 content hash;
        if the hash is unchanged, nothing is returned and downstream LLM work is
        skipped.
        """
        thread_text = self._fetch_thread_html()

        posts = self._parse_thread_html(
            thread_text,
            thread_url=REDEEM_CODE_THREAD,
            server="TW",
            thread_title=THREAD_TITLE,
        )
        if not posts:
            raise ValueError("Bahamut main floor could not be parsed")

        # Use the first post's source_parent_hash as the checkpoint key.
        # All sections share the same parent hash, so this is stable.
        parent_sha = posts[0].get("source_parent_hash", posts[0]["content_sha256"])
        if _checkpoint_hash(checkpoint) == parent_sha:
            logger.info("Bahamut main floor unchanged; skipping LLM processing")
            return [], None

        checkpoint_update = {
            "last_seen_text_sha256": parent_sha,
            "last_seen_created_at": posts[0].get("created_at") or "",
            "last_seen_url": REDEEM_CODE_THREAD,
            "last_seen_text_snippet": compact_text[:config.CHECKPOINT_SNIPPET_MAX_CHARS]
            if (compact_text := posts[0].get("text", "")) else "",
        }
        logger.info("Bahamut main floor changed: %s", parent_sha[:12])
        return posts, checkpoint_update

    @staticmethod
    def _parse_thread_html(
        html: bytes | str,
        thread_url: str,
        server: str,
        thread_title: str,
    ) -> list[dict]:
        """
        Parse Bahamut thread HTML into the first-floor normalized posts.

        For mixed-server Bahamut first-floor posts, this method now splits the
        content into TW / JP / GL synthetic posts BEFORE sending to the LLM,
        using newline-preserving section text and flexible heading anchors.
        Each synthetic post carries the parent's compact-text SHA256 as
        source_parent_hash for traceability.

        This is a pure parser — no network calls. It intentionally ignores all
        reply floors because SeSe maintains the complete mixed-server code list in
        the main floor.
        """
        if isinstance(html, bytes):
            html = html.decode("utf-8", errors="replace")
        soup = BeautifulSoup(html, "html.parser")
        post_bodies = soup.find_all("div", class_="c-post__body")
        if not post_bodies:
            return []

        body = post_bodies[0]
        compact_text = body.get_text(strip=True)
        if len(compact_text) < 10:
            return []

        nl_text = body.get_text("\n", strip=True)

        post_headers = soup.find_all("div", class_="c-post__header")
        header = post_headers[0] if post_headers else None
        created_at, timestamp_source = _extract_created_at(header)
        parent_sha = _text_sha256(compact_text)
        has_image = bool(body.find("img"))
        media_urls = [
            img.get("src", "")
            for img in body.find_all("img")
            if img.get("src")
        ] if has_image else []

        # Split into sections
        sections, warnings = split_bahamut_sections(nl_text, compact_text, parent_sha)

        for w in warnings:
            logger.warning("Bahamut section split: %s", w)

        # P2-A (audit F5): bounded raw-payload observability. The full
        # Bahamut HTML is NOT persisted to the DB; we only keep a
        # sha256 of the parent body (lets operators verify the payload
        # against a saved fixture), a bounded excerpt of the parent
        # body (lets them see the actual content shape), and a source
        # kind. ``parent_sha`` and ``compact_text`` are the same values
        # used for the existing checkpoint identity, so the raw-payload
        # sha256 stays in lock-step with the per-cycle checkpoint —
        # critical for "the DB sha matches the upstream snapshot" debug
        # flows.
        raw_payload_sha256 = parent_sha
        raw_payload_excerpt = compact_text[: config.RAW_PAYLOAD_EXCERPT_MAX_CHARS]
        raw_source_kind = "bahamut_html"

        # Fill in per-section metadata
        for sec in sections:
            sec["url"] = thread_url
            sec["account"] = thread_title
            sec["created_at"] = created_at
            sec["has_image"] = has_image
            sec["media_urls"] = media_urls
            sec["_timestamp_source"] = timestamp_source
            # P2-A bounded observability — same parent-level values are
            # attached to each synthetic section (TW / JP / GL) so the
            # operator can still verify the parent body via any one
            # section's raw_json. See main.py Step 3.
            sec["raw_payload_sha256"] = raw_payload_sha256
            sec["raw_payload_excerpt"] = raw_payload_excerpt
            sec["raw_source_kind"] = raw_source_kind

        return sections
