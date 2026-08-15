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
import json
import logging
import re
from datetime import date as _date
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import requests
from bs4 import BeautifulSoup

import config
from collectors.bahamut_parser import (
    parse_bahamut_section,
    render_bahamut_rows,
)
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

# Exact Co single-floor origin route. The Jina transport wraps this URL.
REDEEM_CODE_THREAD = "https://forum.gamer.com.tw/Co.php?bsn=75028&sn=13937&subbsn=11&bPage=0"
THREAD_TITLE = "兌換碼集中串"
FIRST_FLOOR_POST_ID = "13937"
FIRST_FLOOR_ARTICLE_ID = "cf13937"
JINA_READER_URL = (
    f"{config.BAHAMUT_JINA_READER_BASE_URL.rstrip('/')}/{REDEEM_CODE_THREAD}"
)
# Local DOM identity is the only structural contract enforced against the
# reader's response body. The reader is NOT told which selector to return;
# the Jina Co route returns the canonical Co first-floor HTML directly.
# Uniqueness (exactly one ``section#post_13937`` + one ``article#cf13937``)
# is verified on the parsed response and is the production identity gate.

# Extra-byte detection budget for the bounded streaming reader. The reader
# accumulates at most ``BAHAMUT_JINA_MAX_BODY_BYTES + DETECTION_BUDGET``
# bytes before raising ``reader_response_oversize``. The budget is sized
# to allow at least one final chunk after the cap is reached so a chunked
# transfer that straddles the cap can still be detected as over-limit
# without us ever buffering past ``BAHAMUT_JINA_MAX_BODY_BYTES + budget``.
JINA_STREAM_DETECTION_BUDGET_BYTES = 4096
JINA_STREAM_CHUNK_BYTES = 8192

# ── First-floor boundary verification (t_e95ce493 Fix 1) ────────────────
#
# Local DOM identity (unique ``section#post_13937`` + unique descendant
# ``article#cf13937``) is the only structural contract enforced against
# the reader's response body — no selector trust is sent to the reader.
# A buggy / stale / compromised reader can still merge reply floors
# into the response, but the unique ``cf*`` descendant check + the
# anchor/ledger/marker rules below catch that structurally — not via a
# single marker blacklist.
#
# Three independent checks run on every parsed payload:
#
# 1. Each of the three server-section anchors (``台服更新日``,
#    ``日服更新日``, ``國際服更新日``) appears EXACTLY ONCE in the
#    normalised content. Reply floors do not carry the maintainer's
#    title ledger, so a merged-floor payload either drops an anchor
#    or duplicates one. ``split_bahamut_sections`` already enforces
#    this — see ``anchor_matches`` + ``duplicate_anchor`` warnings.
#
# 2. The maintainer's per-server edit-date ledger (the ``更新日：台-X/Y。
#    日-X/Y。國際-X/Y`` pattern in the title) does NOT appear in the
#    content. Reply floors occasionally copy the same template; a
#    ledger embedded in the body is a structural breach.
#
# 3. The known reply-floor markers list below is empty in the
#    content. Each marker was observed in reply floors of the
#    SeSe aggregation thread (e.g. cf13949, cf13950) but NEVER in
#    the first floor; presence of any marker is direct evidence of
#    a reader merge.
FIRST_FLOOR_REPLY_MARKERS: tuple[str, ...] = (
    # cf13949 pattern: 台版補給福利：OTL26XBEJ
    "台版補給福利",
    # cf13950 / cf13951 patterns: 感謝板友...提供 (user attribution)
    "感謝板友",
    # Reply-floor users quote a specific board user as the source.
    # First floor never carries per-code attribution prose.
    "板友淺羽雪奈",
    "板友落月星輝",
    "板友戀曲",
    "板友史塔夏",
)

# Maintainer's per-server edit-date ledger; only the first floor
# carries this pattern in the title. A copy embedded in the body is
# structural evidence of a merged reply floor.
FIRST_FLOOR_LEDGER_RE = re.compile(
    r"更新日[：:]\s*台[-－]\d{1,2}/\d{1,2}"
)


def _verify_first_floor_boundary(normalized_content: str) -> str | None:
    """Return a BahamutReaderError suffix if boundary is breached, else None.

    The verifier is structural: three independent checks, none of which
    is a single-marker blacklist. A single failing check is enough to
    fail closed.
    """
    # Check 2: ledger not in body.
    if FIRST_FLOOR_LEDGER_RE.search(normalized_content):
        return (
            "ledger_in_body:reply floor leaked the maintainer's "
            "edit-date ledger into the content"
        )
    # Check 3: known reply-floor markers absent.
    for marker in FIRST_FLOOR_REPLY_MARKERS:
        if marker in normalized_content:
            return (
                f"reply_floor_marker:{marker}:reader merged a reply "
                "floor into the first-floor response"
            )
    return None


class BahamutReaderError(RuntimeError):
    """A diagnosable Jina Reader transport or identity validation failure."""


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


def _normalise_semantic_rows(rows: list[dict]) -> list[dict]:
    """Return the stable, complete parser-row shape used by every provider."""
    return [
        {
            "code": str(row.get("code") or ""),
            "server": str(row.get("server") or ""),
            "expiry_hint": str(row.get("expiry_hint") or ""),
            "expiry_format": str(row.get("expiry_format") or ""),
        }
        for row in rows
    ]


def _semantic_code_payload_sha256(posts: list[dict]) -> str:
    """Hash complete deterministic-parser rows in fixed TW → JP → GL order."""
    by_server = {str(post.get("server") or ""): post for post in posts}
    payload: list[dict] = []
    for server in _ORDERED_SERVERS:
        post = by_server.get(server)
        if post is None:
            raise BahamutReaderError(
                f"reader_sections_invalid:semantic_server_missing:{server}"
            )
        rows = parse_bahamut_section(post.get("text", ""), server)
        if not rows:
            raise BahamutReaderError(
                f"reader_sections_invalid:empty_parser_rows:{server}"
            )
        payload.append(
            {"server": server, "rows": _normalise_semantic_rows(rows)}
        )
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return _text_sha256(encoded)


# ── Bounded migration baseline identity (round-2 fix) ────────────────────────
# A legacy ``last_seen_text_sha256`` checkpoint cannot be compared across
# providers. On the one-time migration cycle we absorb the validated
# snapshot as a baseline without exposing posts downstream; that baseline
# must be replayable so the NEXT semantic delta does not re-emit every
# migration-snapshot code as ``new``.
#
# The baseline is the provider-independent normalized parser row set:
# ``{(server, code, expiry_hint, expiry_format)}`` — exactly the same
# shape used by ``_semantic_code_payload_sha256``. We persist it as a
# versioned JSON envelope (``{"version": 1, "rows": [...]}``) inside
# the checkpoint ``cursor_json`` so the next cycle can compute the
# delta against it instead of against an empty set.
_BASELINE_IDENTITY_VERSION = 1
# Defensive size cap. The baseline is supposed to be a few hundred rows
# at most (one per server, bounded by the parser), but a malicious or
# broken reader could hand us a giant first-floor blob. 256 KB keeps
# the JSON envelope under the SQLite cursor_json practical limit and
# is many orders of magnitude larger than any legitimate snapshot.
BASELINE_IDENTITY_MAX_BYTES = 256 * 1024
# Defensive row-count cap. 4096 rows is far above any plausible code
# list and well below what would let a baseline checkpoint bloat the DB.
BASELINE_IDENTITY_MAX_ROWS = 4096

_BASELINE_ALLOWED_SERVERS = frozenset({"TW", "JP", "GL"})
_BASELINE_MAX_CODE_LENGTH = 30
_BASELINE_EXPIRY_FORMATS = frozenset({"date", "date_range", "none"})

# Sentinel that signals "the ``baseline_identity`` key was ABSENT from the
# persisted checkpoint dict" — distinct from any legitimate or corrupt value
# (including falsey ones like ``[]``, ``""``, ``0``, ``None``, ``False``).
# ``fetch_recent_posts`` uses it to decide whether to strict-decode the
# stored value: an absent key is the legacy / fresh-DB migration path
# (no baseline yet); a PRESENT-but-invalid value is a source failure and
# must fail closed via ``_decode_baseline_identity``.
_SENTINEL_ABSENT_BASELINE = object()


def _baseline_json_bytes(envelope: dict) -> int:
    return len(json.dumps(
        envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8"))


def _decode_baseline_identity(baseline: object) -> list[dict]:
    """Strictly decode one persisted baseline envelope or fail closed."""
    if not isinstance(baseline, dict):
        raise BahamutReaderError("baseline_identity:envelope_not_dict")
    if set(baseline) != {"version", "rows"}:
        raise BahamutReaderError("baseline_identity:envelope_shape")
    if baseline.get("version") != _BASELINE_IDENTITY_VERSION:
        raise BahamutReaderError("baseline_identity:unsupported_version")
    rows = baseline.get("rows")
    if not isinstance(rows, list):
        raise BahamutReaderError("baseline_identity:rows_not_list")
    if len(rows) > BASELINE_IDENTITY_MAX_ROWS:
        raise BahamutReaderError("baseline_identity:row_cap")
    normalized: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise BahamutReaderError("baseline_identity:row_not_dict")
        if set(row) != {"server", "code", "expiry_hint", "expiry_format"}:
            raise BahamutReaderError("baseline_identity:row_shape")
        server, code = row["server"], row["code"]
        expiry_hint, expiry_format = row["expiry_hint"], row["expiry_format"]
        if not isinstance(server, str) or server not in _BASELINE_ALLOWED_SERVERS:
            raise BahamutReaderError("baseline_identity:server")
        if (not isinstance(code, str) or not code or
                len(code) > _BASELINE_MAX_CODE_LENGTH):
            raise BahamutReaderError("baseline_identity:code")
        if not isinstance(expiry_hint, str):
            raise BahamutReaderError("baseline_identity:expiry_hint")
        if not isinstance(expiry_format, str) or expiry_format not in _BASELINE_EXPIRY_FORMATS:
            raise BahamutReaderError("baseline_identity:expiry_format")
        key = (server, code)
        if key in seen:
            raise BahamutReaderError("baseline_identity:duplicate_row")
        seen.add(key)
        normalized.append({
            "server": server, "code": code,
            "expiry_hint": expiry_hint, "expiry_format": expiry_format,
        })
    if _baseline_json_bytes({"version": _BASELINE_IDENTITY_VERSION, "rows": normalized}) > BASELINE_IDENTITY_MAX_BYTES:
        raise BahamutReaderError("baseline_identity:byte_cap")
    return normalized


def _merge_baseline_identity(previous: object, current: object) -> dict:
    """Union validated identities; current metadata deterministically wins."""
    previous_rows = _decode_baseline_identity(previous)
    current_rows = _decode_baseline_identity(current)
    merged = {(row["server"], row["code"]): row for row in previous_rows}
    merged.update({(row["server"], row["code"]): row for row in current_rows})
    rows = [merged[key] for key in sorted(merged)]
    envelope = {"version": _BASELINE_IDENTITY_VERSION, "rows": rows}
    if len(rows) > BASELINE_IDENTITY_MAX_ROWS:
        raise BahamutReaderError("baseline_identity:row_cap")
    if _baseline_json_bytes(envelope) > BASELINE_IDENTITY_MAX_BYTES:
        raise BahamutReaderError("baseline_identity:byte_cap")
    return envelope


def _build_baseline_identity(posts: list[dict]) -> dict:
    """Return the versioned, bounded baseline identity for ``posts``.

    The result is the shape persisted in the migration checkpoint:
    ``{"version": 1, "rows": [{"server": ..., "code": ..., ...}, ...]}``.
    The row set is sorted by ``(server, code)`` so the snapshot is
    stable across runs / providers, and truncated to
    ``BASELINE_IDENTITY_MAX_ROWS`` so a malformed reader cannot blow
    up the checkpoint JSON envelope.
    """
    rows: list[dict] = []
    for post in posts:
        server = str(post.get("server") or "")
        section_text = post.get("text", "") or ""
        if not server:
            continue
        for row in parse_bahamut_section(section_text, server):
            rows.append(
                {
                    "server": server,
                    "code": str(row.get("code") or ""),
                    "expiry_hint": str(row.get("expiry_hint") or ""),
                    "expiry_format": str(row.get("expiry_format") or ""),
                }
            )
    rows.sort(key=lambda row: (row["server"], row["code"]))
    envelope = {"version": _BASELINE_IDENTITY_VERSION, "rows": rows}
    _decode_baseline_identity(envelope)
    return envelope


def _baseline_row_keys(baseline: dict | None) -> set[tuple[str, str]]:
    """Return the ``{(server, code)}`` key set of a baseline identity envelope."""
    return {(row["server"], row["code"])
            for row in _decode_baseline_identity(baseline)}


def _filter_posts_against_baseline(
    posts: list[dict],
    baseline_keys: set[tuple[str, str]],
) -> tuple[list[dict], set[tuple[str, str]]]:
    """Drop posts whose every parser row is in ``baseline_keys``.

    Returns the kept posts plus the union of ``(server, code)`` keys
    they DO carry, so the caller can extend the baseline atomically
    on emit. Posts whose rows are entirely in the baseline collapse
    to nothing (no new codes to publish, no posts to surface).

    This is the round-2 fix for the legacy-migration replay: on a
    cycle AFTER the migration baseline has been absorbed, only rows
    absent from the baseline become new / publishable. Rows that
    existed at migration time remain baseline forever and never
    enter the publish queue.
    """
    if not baseline_keys:
        return posts, set()
    kept: list[dict] = []
    new_keys: set[tuple[str, str]] = set()
    for post in posts:
        server = str(post.get("server") or "")
        section_text = post.get("text", "") or ""
        rows = parse_bahamut_section(section_text, server)
        if not rows:
            # No rows parsed — preserve the post verbatim (parser
            # boundary / fixture shape). It will be re-classified
            # on the next cycle when the parser matches.
            kept.append(post)
            continue
        post_keys = {
            (server, str(row.get("code") or ""))
            for row in rows
            if str(row.get("code") or "")
        }
        if post_keys.issubset(baseline_keys):
            # Every row was in the migration baseline — suppress.
            continue
        kept.append(post)
        new_keys |= {key for key in post_keys if key not in baseline_keys}
    return kept, new_keys


def _filter_post_codes_against_baseline(
    posts: list[dict],
    baseline_keys: set[tuple[str, str]],
) -> list[dict]:
    """Drop individual ``(code, server)`` rows inside each post that
    are already in ``baseline_keys``.

    A post whose rows are partly baseline and partly new must keep
    ONLY the new rows so downstream extraction does not re-extract
    migration-snapshot codes as new. Returns a deep-enough copy of
    ``posts`` that mutates ``text`` to drop baseline rows in place.

    This is the second half of the round-2 fix: callers that want
    to keep the synthetic post shape but only emit delta rows use
    this; callers that want to drop the whole post if every row is
    baseline use ``_filter_posts_against_baseline``.
    """
    if not baseline_keys:
        return posts
    filtered: list[dict] = []
    for post in posts:
        server = str(post.get("server") or "")
        section_text = post.get("text", "") or ""
        rows = parse_bahamut_section(section_text, server)
        if not rows:
            filtered.append(post)
            continue
        new_rows = [
            row for row in rows
            if (server, str(row.get("code") or "")) not in baseline_keys
        ]
        suppressed_rows = len(rows) - len(new_rows)
        logger.info(
            "Bahamut baseline delta %s: total_rows=%d "
            "baseline_rows=%d emitted_rows=%d",
            server,
            len(rows),
            suppressed_rows,
            len(new_rows),
        )
        if not new_rows:
            continue

        try:
            kept_text = render_bahamut_rows(new_rows, server)
        except ValueError as exc:
            raise BahamutReaderError(
                f"baseline_delta_render_invalid:{server}:{exc}"
            ) from exc

        # Text is the durable representation consumed by both the fresh and
        # resume parser-primary paths. Prove that rendering preserved every
        # logical row (including its expiry metadata and order) before the
        # post can leave the collector boundary.
        reparsed_rows = parse_bahamut_section(kept_text, server)
        if reparsed_rows != new_rows:
            raise BahamutReaderError(
                "baseline_delta_roundtrip_mismatch:"
                f"{server}:{len(reparsed_rows)}/{len(new_rows)}"
            )

        new_post = dict(post)
        new_post["text"] = kept_text
        new_post["content_sha256"] = _text_sha256(kept_text)
        new_post["_bahamut_parser_rows"] = len(new_rows)
        filtered.append(new_post)
    return filtered


def _apply_semantic_identity(posts: list[dict], semantic_sha: str) -> None:
    """Use provider-independent semantic identity for post IDs and provenance."""
    for post in posts:
        post["source_parent_hash"] = semantic_sha
        post["id"] = f"bh_{semantic_sha[:12]}_{post['server'].lower()}"


def _reader_request_headers() -> dict[str, str]:
    """Build documented raw-HTML/no-cache headers; no selector trust is sent."""
    return {
        "Accept": "text/html",
        "X-No-Cache": "true",
        "X-Respond-With": "html",
        "X-Robots-Txt": "Googlebot",
        "X-Engine": "auto",
        "Connection": "close",
    }


def _canonical_thread_identity(url: str) -> tuple[str, str, str]:
    """Return ``(host, bsn, snA)`` for a Bahamut thread URL."""
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    return (
        (parsed.hostname or "").lower(),
        (query.get("bsn") or [""])[0],
        (query.get("snA") or [""])[0],
    )


def _parse_server_update_dates(title: str, fetched_at: str) -> dict[str, str]:
    """Derive per-server edit dates from the thread maintainer's title ledger.

    Reader's ``publishedTime`` is the original floor publication time, not the
    latest edit timestamp, so this parser deliberately never consumes it.
    """
    match = re.search(
        r"更新日[：:]\s*台[-－](\d{1,2})/(\d{1,2})。?"
        r"日[-－](\d{1,2})/(\d{1,2})。?"
        r"國際[-－](\d{1,2})/(\d{1,2})",
        title,
    )
    if not match:
        raise BahamutReaderError("reader_identity:title_update_dates_missing")
    try:
        # t_e95ce493 Fix 4: handle year-rollover. Each per-server
        # ``(month, day)`` in the title ledger is ambiguous between
        # the current year and the previous year — we observe on
        # ``fetched_at`` and must pick the year that lands AT or
        # BEFORE the observation. Rolling back only when the date
        # would be in the future avoids the audit scenario where
        # observing on ``2027-01-15`` with title ``台-12/31`` would
        # otherwise produce ``TW=2027-12-31`` (a year in the future).
        fetched_date = datetime.fromisoformat(
            fetched_at.replace("Z", "+00:00")
        ).date()
        values = [int(value) for value in match.groups()]
        return _resolve_update_dates_with_year_rollover(
            values, fetched_date
        )
    except ValueError as exc:
        raise BahamutReaderError(
            f"reader_identity:title_update_dates_invalid:{exc}"
        ) from exc


def _resolve_update_dates_with_year_rollover(
    values: list[int], fetched_date: _date
) -> dict[str, str]:
    """Resolve each ``(month, day)`` to ``(year, month, day)`` with year-rollover.

    The maintainer's title ledger is month/day only — the year is
    implicit. The rule: pick the year that lands on or before the
    fetched_at observation date, rolling back one year when the
    naive ``(year, month, day)`` would be in the future.

    Concrete audit scenarios:

      * fetched=2027-01-15, title=台-12/31 → naive 2027-12-31 (future);
        roll back to 2026-12-31.
      * fetched=2026-12-31, title=台-1/1 → naive 2026-01-01 (past);
        that's correct — do NOT roll forward (the maintainer is
        recording future edits that haven't happened yet, but the
        ledger only flows from past into present so a past date is
        already plausible). Actually wait — see note below.
      * fetched=2026-07-19, title=台-7/13 → naive 2026-07-13 (past);
        that's correct.
    """
    year = fetched_date.year

    def _resolve(month: int, day: int) -> _date:
        candidate = datetime(year, month, day).date()
        if candidate > fetched_date:
            # Audit scenario: 12/31 observed in mid-January.
            candidate = datetime(year - 1, month, day).date()
        return candidate

    return {
        "TW": _resolve(values[0], values[1]).isoformat(),
        "JP": _resolve(values[2], values[3]).isoformat(),
        "GL": _resolve(values[4], values[5]).isoformat(),
    }


def _normalise_reader_markdown(content: str) -> str:
    """Normalize Reader headings and one-line entries for the line parser."""
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    replacements = {
        "**台****服**": "台服更新日",
        "**台服**": "台服更新日",
        "**日服**": "日服更新日",
        "**國際服**": "國際服更新日",
    }
    normalized = normalized.replace("更新日 兌換期限", "兌換期限")
    for source, target in replacements.items():
        normalized = normalized.replace(source, target)

    # Reader markdown flattens each ``<code><br><expiry>`` pair to one line
    # (``RWZW7AM-`` / ``VALORACT 5/29``). The existing deterministic
    # parser intentionally expects alternating code/date lines. Expand only
    # the suffix forms that parser already accepts; leave prose untouched.
    expanded: list[str] = []
    entry_re = re.compile(
        r"^(.+?)\s*(\d{1,2}/\d{1,2}(?:\s*[~－～-]\s*\d{1,2}/\d{1,2})?|[-—–])$"
    )
    code_with_description_re = re.compile(
        r"^([A-Z0-9.]{4,30})\s+(\d{1,2}/\d{1,2})(\*.+)$"
    )
    date_range_re = re.compile(
        r"^\d{1,2}/\d{1,2}\s*[~－～-]\s*\d{1,2}/\d{1,2}$"
    )
    for line in normalized.splitlines():
        stripped = line.strip()
        code_with_description = code_with_description_re.match(stripped)
        if code_with_description:
            expanded.extend(code_with_description.groups())
            continue
        match = None if date_range_re.match(stripped) else entry_re.match(stripped)
        if match and match.group(1).strip():
            expanded.extend((match.group(1).strip(), match.group(2).strip()))
        else:
            expanded.append(line)
    return "\n".join(expanded)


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

    @property
    def _provider(self) -> str:
        """Resolve the reversible provider flag at the call boundary."""
        return config.BAHAMUT_FETCH_PROVIDER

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

    def _fetch_thread_payload(self) -> tuple[str, str, int]:
        """Fetch the Reader JSON envelope using a fresh requests session.

        t_e95ce493 Fix 3: ``fetched_at`` is captured INSIDE the success
        branch — i.e. AFTER the HTTP response body is in hand — so a
        timeout-then-success cycle reports the actual successful-response
        observation time, not the start-of-first-attempt timestamp.

        Previously: ``fetched_at = datetime.now(...)`` was set BEFORE the
        retry loop; on a 30s timeout followed by a successful retry, the
        checkpoint carried the start-of-first-attempt timestamp (e.g.
        30+ seconds before the actual success), inflating the freshness
        signal and misaligning with the real HTTP round-trip.
        """

        def attempt() -> tuple[str, str, int]:
            session = requests.Session()
            session.headers.update(_reader_request_headers())
            try:
                response = session.get(JINA_READER_URL, timeout=self._timeout)
            finally:
                session.close()
            status = int(response.status_code)
            if status != 200:
                raise requests.HTTPError(
                    f"Bahamut Jina Reader returned status {status}"
                )
            text = response.text
            if not text.strip():
                raise BahamutReaderError("reader_empty_response")
            # Capture the observation time AFTER the response lands so
            # the timestamp reflects the successful-response moment.
            # See the docstring above for the timeout→success motivation.
            fetched_at = datetime.now(timezone.utc).isoformat()
            return text, fetched_at, status

        return fetch_with_retry(attempt, label="bahamut_jina_reader")

    def _fetch_co_html(self) -> tuple[bytes, str, int]:
        """Fetch the exact Co floor as bounded raw HTML via Jina Reader.

        The fetch is bounded: the response is consumed via
        ``iter_content`` in ``JINA_STREAM_CHUNK_BYTES`` chunks and we
        stop as soon as the running total exceeds
        ``BAHAMUT_JINA_MAX_BODY_BYTES``. ``.content`` / ``.text`` are
        NEVER touched on the response — Requests would otherwise buffer
        the full body before we got a chance to enforce the cap.
        ``Content-Length`` is honoured only as a fast-fail pre-check;
        it is NOT trusted as the sole bound because the upstream may
        lie, omit the header, or use chunked transfer.

        Resources are closed on every exit path (success, non-200,
        timeout, malformed stream, oversize). A fresh ``Session`` is
        opened per attempt; the retry helper preserves the existing
        transient-retry policy and the success-time ``fetched_at``
        contract from ``_fetch_thread_payload``.
        """
        def attempt() -> tuple[bytes, str, int]:
            cap = int(config.BAHAMUT_JINA_MAX_BODY_BYTES)
            budget = JINA_STREAM_DETECTION_BUDGET_BYTES
            session = requests.Session()
            session.headers.update(_reader_request_headers())
            response = None
            try:
                response = session.get(
                    JINA_READER_URL,
                    timeout=self._timeout,
                    stream=True,
                )
                if response.status_code != 200:
                    raise requests.HTTPError(
                        f"Bahamut Jina Reader returned status {response.status_code}"
                    )
                # Fast-fail pre-check on an HONEST ``Content-Length``.
                # We do NOT trust this header — it may lie, be missing,
                # or use chunked transfer — but if the upstream
                # advertises more than cap bytes up front, we can save
                # the chunked-read round trip. The header lookup is
                # defensive: some test fakes do not expose ``headers``,
                # and a real ``requests`` Response always does.
                declared: str | None = None
                headers = getattr(response, "headers", None)
                if headers is not None:
                    try:
                        declared = headers.get("Content-Length")
                    except (AttributeError, TypeError):
                        declared = None
                if declared is not None:
                    try:
                        declared_int = int(str(declared).strip())
                    except (TypeError, ValueError):
                        declared_int = None
                    if declared_int is not None and declared_int > cap + budget:
                        raise BahamutReaderError(
                            f"reader_response_oversize:declared={declared_int}"
                        )
                chunks: list[bytes] = []
                total = 0
                # Read with bounded chunks. ``iter_content`` returns
                # whatever the underlying connection can deliver — we
                # always use a chunk size that is small enough to keep
                # the in-process buffer proportional to the cap.
                for chunk in response.iter_content(chunk_size=JINA_STREAM_CHUNK_BYTES):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > cap + budget:
                        # Honor the cap: drop the over-limit chunk so
                        # we never buffer past the configured bound.
                        raise BahamutReaderError(
                            "reader_response_oversize:streamed"
                        )
                    chunks.append(chunk)
                body = b"".join(chunks)
                # Drop references so a GC bug can't keep the buffer
                # alive longer than the function lifetime.
                chunks = []
                if not body.strip():
                    raise BahamutReaderError("reader_empty_response")
                if len(body) > cap:
                    raise BahamutReaderError("reader_response_oversize:exceeded_cap")
                fetched_at = datetime.now(timezone.utc).isoformat()
                return body, fetched_at, 200
            finally:
                # Close response and session on every exit path —
                # success, non-200, timeout, malformed stream,
                # oversize. Do this BEFORE returning so the caller
                # never sees an open socket.
                if response is not None:
                    try:
                        response.close()
                    except Exception:
                        pass
                try:
                    session.close()
                except Exception:
                    pass
        return fetch_with_retry(attempt, label="bahamut_jina_co_html")

    @staticmethod
    def _parse_co_html(html: bytes, *, fetched_at: str, http_status: int) -> tuple[list[dict], dict]:
        soup = BeautifulSoup(html, "html.parser")
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        if THREAD_TITLE not in title:
            raise BahamutReaderError("reader_identity:title_mismatch")
        expected_canonical = "https://forum.gamer.com.tw/Co.php?bsn=75028&sn=13937"
        canonical: list[str] = []
        for link in soup.find_all("link", rel="canonical"):
            href = link.get("href")
            if href is None:
                continue
            # BeautifulSoup already HTML-decodes the attribute value, so the
            # canonical link's ``&amp;``-encoded ``&`` comes back as ``&``.
            canonical.append(str(href))
        if canonical != [expected_canonical]:
            raise BahamutReaderError("reader_identity:canonical_missing_or_ambiguous")
        sections = soup.select("section#post_13937")
        articles = soup.select("article#cf13937")
        all_cf = soup.find_all("article", id=lambda value: isinstance(value, str) and value.startswith("cf"))
        if len(sections) != 1 or len(articles) != 1 or len(all_cf) != 1 or all_cf[0].get("id") != "cf13937":
            raise BahamutReaderError("reader_identity:dom_identity_mismatch")
        section, article = sections[0], articles[0]
        if article not in section.find_all("article"):
            raise BahamutReaderError("reader_identity:article_outside_section")
        nl_text = article.get_text("\n", strip=True)
        compact = article.get_text(strip=True)
        if not compact:
            raise BahamutReaderError("reader_empty_content")
        update_dates = _parse_server_update_dates(title, fetched_at)
        raw_sha = _text_sha256(compact)
        posts, warnings = split_bahamut_sections(nl_text, compact, raw_sha)
        if warnings or [p["server"] for p in posts] != _ORDERED_SERVERS:
            raise BahamutReaderError(
                "reader_sections_invalid:"
                + ",".join(warnings or ["server_order"])
            )
        for post in posts:
            rows = parse_bahamut_section(post["text"], post["server"])
            if not rows:
                raise BahamutReaderError(
                    f"reader_sections_invalid:empty_parser_rows:{post['server']}"
                )
            post.update(
                url=expected_canonical,
                account=title,
                created_at=fetched_at,
                fetched_at=fetched_at,
                server_update_date=update_dates[post["server"]],
                _bahamut_parser_rows=len(rows),
                raw_payload_sha256=raw_sha,
                raw_payload_excerpt=compact[
                    : config.RAW_PAYLOAD_EXCERPT_MAX_CHARS
                ],
                raw_source_kind="bahamut_jina_co_html",
            )
        semantic_sha = _semantic_code_payload_sha256(posts)
        _apply_semantic_identity(posts, semantic_sha)
        baseline_identity = _build_baseline_identity(posts)
        update = {
            "last_seen_code_payload_sha256": semantic_sha,
            "last_seen_text_sha256": raw_sha,
            "last_seen_created_at": fetched_at,
            "last_seen_url": expected_canonical,
            "last_seen_text_snippet": compact[
                : config.CHECKPOINT_SNIPPET_MAX_CHARS
            ],
            "fetched_at": fetched_at,
            "http_status": http_status,
            "title": title,
            "canonical_url": expected_canonical,
            "server_update_dates": update_dates,
            # Bounded migration baseline identity (round-2 fix). The
            # provider-independent normalized parser-row set is
            # persisted so the NEXT semantic delta can compute the
            # genuine new/baseline split without re-emitting the
            # migration snapshot as ``new``. Versioned for future
            # migration-shape changes; see
            # ``_build_baseline_identity`` for the row/byte caps.
            "baseline_identity": baseline_identity,
        }
        return posts, update

    @staticmethod
    def _parse_reader_payload(
        payload_text: str,
        *,
        fetched_at: str,
        http_status: int,
    ) -> tuple[list[dict], dict]:
        """Validate and parse one fixed-floor Reader JSON envelope."""
        try:
            payload = json.loads(payload_text)
        except (TypeError, json.JSONDecodeError) as exc:
            raise BahamutReaderError(f"reader_non_json:{exc}") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            raise BahamutReaderError("reader_json:data_object_missing")

        data = payload["data"]
        if payload.get("code") != 200 or data.get("httpStatus") != 200:
            raise BahamutReaderError(
                "reader_challenge_or_upstream_error:"
                f"code={payload.get('code')};httpStatus={data.get('httpStatus')}"
            )

        title = data.get("title")
        content = data.get("content")
        url = data.get("url")
        if not isinstance(title, str) or THREAD_TITLE not in title:
            raise BahamutReaderError("reader_identity:title_mismatch")
        if not isinstance(content, str) or not content.strip():
            raise BahamutReaderError("reader_empty_content")
        if not isinstance(url, str):
            raise BahamutReaderError("reader_identity:url_missing")

        expected_identity = _canonical_thread_identity(REDEEM_CODE_THREAD)
        if _canonical_thread_identity(url) != expected_identity:
            raise BahamutReaderError(f"reader_identity:url_mismatch:{url}")

        external = data.get("external")
        canonical = external.get("canonical") if isinstance(external, dict) else None
        canonical_urls = list(canonical) if isinstance(canonical, dict) else []
        if len(canonical_urls) != 1:
            raise BahamutReaderError("reader_identity:canonical_missing_or_ambiguous")
        canonical_url = canonical_urls[0]
        if canonical_url != REDEEM_CODE_THREAD:
            raise BahamutReaderError(
                f"reader_identity:canonical_mismatch:{canonical_url}"
            )

        update_dates = _parse_server_update_dates(title, fetched_at)
        body_digest = _text_sha256(content)
        normalized = _normalise_reader_markdown(content)
        # t_e95ce493 Fix 1: structural first-floor boundary check. Must
        # run BEFORE the section split so a reader that merged a reply
        # floor into the response is rejected before any non-first-floor
        # code (e.g. reply-floor OTL26XBEJ) is parsed into a section's
        # code list. This verification does NOT trust any selector sent
        # to the reader — the reader is given only the canonical Co URL.
        boundary_violation = _verify_first_floor_boundary(normalized)
        if boundary_violation:
            raise BahamutReaderError(
                f"reader_floor_boundary:{boundary_violation}"
            )
        sections, warnings = split_bahamut_sections(
            normalized, normalized.replace("\n", ""), body_digest
        )
        if warnings or [section["server"] for section in sections] != _ORDERED_SERVERS:
            raise BahamutReaderError(
                "reader_sections_invalid:" + ",".join(warnings or ["server_order"])
            )

        from collectors.bahamut_parser import parse_bahamut_section

        for section in sections:
            rows = parse_bahamut_section(section["text"], section["server"])
            if not rows:
                raise BahamutReaderError(
                    f"reader_sections_invalid:empty_parser_rows:{section['server']}"
                )
            section.update({
                "url": canonical_url,
                "account": title,
                "created_at": fetched_at,
                "fetched_at": fetched_at,
                "has_image": False,
                "media_urls": [],
                "_timestamp_source": "fetched_at",
                "server_update_date": update_dates[section["server"]],
                "_bahamut_parser_rows": len(rows),
                "raw_payload_sha256": body_digest,
                "raw_payload_excerpt": content[
                    : config.RAW_PAYLOAD_EXCERPT_MAX_CHARS
                ],
                "raw_source_kind": "bahamut_jina_reader_markdown",
            })

        update = {
            "last_seen_text_sha256": body_digest,
            "last_seen_created_at": fetched_at,
            "last_seen_url": canonical_url,
            "last_seen_text_snippet": content[
                : config.CHECKPOINT_SNIPPET_MAX_CHARS
            ],
            "fetched_at": fetched_at,
            "http_status": http_status,
            "title": title,
            "canonical_url": canonical_url,
            "server_update_dates": update_dates,
        }
        return sections, update

    def fetch_recent_posts(
        self, checkpoint: dict | None = None
    ) -> tuple[list[dict], dict | None]:
        """
        Fetch the SeSe main-floor code list from Bahamut.

        Every cycle re-fetches the fixed thread because the first floor is edited
        in place. The checkpoint is the first floor's full SHA256 content hash;
        if the hash is unchanged, nothing is returned and downstream LLM work is
        skipped.

        Production has exactly one Jina Co raw-HTML path. The legacy
        ``legacy_json_fixture`` checkpoint-controlled branch that re-routed
        ``jina_reader`` requests into the obsolete JSON-envelope parser was
        removed (round-2 fix) — it was a test-only seam that contradicted the
        active contract and could have been triggered into production by a
        poisoned checkpoint row.

        Migration baseline contract:
          * A legacy ``last_seen_text_sha256`` checkpoint is migrated on the
            first successful parse — the snapshot is absorbed into a
            bounded baseline identity, zero posts are emitted, zero
            ``extracted_codes`` rows are written, zero publisher calls.
          * On subsequent cycles, every emitted post is filtered against
            the persisted baseline identity so codes that existed at
            migration time cannot be re-emitted as ``new``. Codes absent
            from the baseline are the only rows that ever become
            ``new`` / publishable.
        """
        if self._provider == "jina_reader":
            html, fetched_at, http_status = self._fetch_co_html()
            posts, checkpoint_update = self._parse_co_html(
                html, fetched_at=fetched_at, http_status=http_status
            )
        elif self._provider == "desktop_html":
            thread_text = self._fetch_thread_html()
            posts = self._parse_thread_html(
                thread_text,
                thread_url=config.BAHAMUT_THREAD_URL,
                server="TW",
                thread_title=THREAD_TITLE,
            )
            if not posts:
                checkpoint_update = None
            else:
                semantic_sha = _semantic_code_payload_sha256(posts)
                _apply_semantic_identity(posts, semantic_sha)
                raw_sha = str(
                    posts[0].get("raw_payload_sha256") or ""
                )
                fetched_at = str(posts[0].get("created_at") or "")
                snippet = "".join(
                    str(post.get("text") or "") for post in posts
                )[: config.CHECKPOINT_SNIPPET_MAX_CHARS]
                checkpoint_update = {
                    "last_seen_code_payload_sha256": semantic_sha,
                    "last_seen_text_sha256": raw_sha,
                    "last_seen_created_at": fetched_at,
                    "last_seen_url": config.BAHAMUT_THREAD_URL,
                    "last_seen_text_snippet": snippet,
                    "fetched_at": fetched_at,
                    "canonical_url": config.BAHAMUT_THREAD_URL,
                    # Provider-independent baseline identity is built
                    # from the same parser rows that drive
                    # ``semantic_sha``. Keeping it in the
                    # ``desktop_html`` path means Co→desktop→Co
                    # permutations preserve the full delta contract,
                    # not just the hash. See
                    # ``_build_baseline_identity`` for the row/byte
                    # caps and the round-2 fix rationale.
                    "baseline_identity": _build_baseline_identity(posts),
                }
        else:
            raise ValueError(
                f"Unsupported Bahamut fetch provider: {self._provider}"
            )
        if not posts:
            raise ValueError("Bahamut main floor could not be parsed")

        semantic_sha = str(
            (checkpoint_update or {}).get("last_seen_code_payload_sha256")
            or posts[0].get("source_parent_hash")
            or posts[0]["content_sha256"]
        )
        checkpoint_semantic_sha = (checkpoint or {}).get(
            "last_seen_code_payload_sha256"
        )
        # The baseline we filter against is the PREVIOUS cycle's
        # baseline identity (loaded from the checkpoint argument), NOT
        # the one we're about to persist in ``checkpoint_update``.
        # Filtering against the current snapshot would always produce
        # an empty delta (every row is in the snapshot of itself),
        # which is exactly the round-2 regression we are fixing.
        # Round-3 fix: distinguish an ABSENT ``baseline_identity`` key
        # (no migration baseline yet) from a PRESENT-BUT-INVALID value
        # (corrupted persisted state). Using ``... or {}`` would erase
        # falsey-but-malformed values like ``[]``, ``""``, ``0``,
        # ``None`` and falsey non-dicts, letting a corrupted row silently
        # degrade into "no baseline" and replay the snapshot as ``new``.
        # A corrupted persisted baseline is a source failure and must
        # fail diagnostically via ``_decode_baseline_identity``.
        prev_baseline_identity = (
            (checkpoint or {}).get("baseline_identity", _SENTINEL_ABSENT_BASELINE)
        )
        # The current cycle's baseline is always advanced — even on
        # the early-return paths below — so the next cycle can delta
        # against it. ``checkpoint_update`` already carries the full
        # snapshot baseline. Same key-presence rule applies.
        current_baseline_identity = (
            (checkpoint_update or {}).get(
                "baseline_identity", _SENTINEL_ABSENT_BASELINE
            )
        )
        # Decode the persisted envelope before any delta decision. A malformed
        # checkpoint is a source failure, never an empty baseline fallback.
        # Strict-decode whenever the key is PRESENT, regardless of truthiness:
        # ``[]``, ``""``, ``0``, ``None`` and falsey non-dicts all fail
        # diagnostically via ``_decode_baseline_identity``. An absent key
        # (sentinel) is the only path that skips the strict decode — that
        # path is the legacy / fresh-DB migration branch where the previous
        # cycle genuinely has no baseline yet.
        if prev_baseline_identity is not _SENTINEL_ABSENT_BASELINE:
            _decode_baseline_identity(prev_baseline_identity)
        if current_baseline_identity is not _SENTINEL_ABSENT_BASELINE:
            _decode_baseline_identity(current_baseline_identity)
        if prev_baseline_identity is not _SENTINEL_ABSENT_BASELINE:
            if checkpoint_update is None:
                raise BahamutReaderError("baseline_identity:update_missing")
            checkpoint_update["baseline_identity"] = _merge_baseline_identity(
                prev_baseline_identity, current_baseline_identity
            )
        if checkpoint_semantic_sha == semantic_sha:
            logger.info("Bahamut semantic payload unchanged; skipping processing")
            return [], None

        # A pre-semantic checkpoint cannot be compared across providers. After
        # a fully validated parse, absorb the current semantic payload as a
        # one-time migration baseline without exposing posts downstream. This
        # intentionally trades the provider-switch window for no historical
        # republish; deployment review must inspect the live migration sample.
        if checkpoint and not checkpoint_semantic_sha:
            logger.info(
                "Bahamut legacy checkpoint migrated to semantic baseline: "
                "semantic_sha=%s baseline_rows=%d",
                semantic_sha[:12],
                len((current_baseline_identity or {}).get("rows") or []),
            )
            return [], checkpoint_update

        # Round-2 fix: filter every post against the PREVIOUS cycle's
        # baseline identity. Migration-snapshot codes remain baseline
        # forever and must NOT enter the publish queue on any future
        # cycle; only codes absent from the previous baseline become
        # new / publishable. The trimmed post shape (with baseline
        # rows removed from ``text``) is propagated downstream so the
        # LLM / parser path never sees a migration-snapshot code.
        # Round-3: key-presence sentinel — when the persisted checkpoint
        # had NO ``baseline_identity`` key, skip the filter (fresh-DB /
        # migration branch); when the key was present, the strict decode
        # above already validated the dict, so we can safely call
        # ``_baseline_row_keys`` on it.
        if prev_baseline_identity is not _SENTINEL_ABSENT_BASELINE:
            baseline_keys = _baseline_row_keys(prev_baseline_identity)
            kept_posts = _filter_post_codes_against_baseline(
                posts, baseline_keys
            )
            if not kept_posts:
                logger.info(
                    "Bahamut semantic delta was entirely baseline; "
                    "no new codes to emit (semantic_sha=%s)",
                    semantic_sha[:12],
                )
                return [], checkpoint_update
            suppressed = len(posts) - len(kept_posts)
            if suppressed:
                logger.info(
                    "Bahamut migration baseline suppressed %d post(s) "
                    "whose every code is in the migration snapshot",
                    suppressed,
                )
            posts = kept_posts

        if self._provider == "jina_reader":
            for post in posts:
                actual_rows = len(
                    parse_bahamut_section(post["text"], post["server"])
                )
                expected_rows = post.get("_bahamut_parser_rows")
                if expected_rows is None or actual_rows != int(expected_rows):
                    raise BahamutReaderError(
                        "reader_sections_invalid:parser_row_mismatch:"
                        f"{post.get('server')}:{actual_rows}/{expected_rows}"
                    )

        logger.info("Bahamut semantic payload changed: %s", semantic_sha[:12])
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
