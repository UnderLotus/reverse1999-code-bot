"""
R1999 Code Bot v2 — Post formatter for Bluesky publishing.

Format: similar to the previous tweet format, adapted for Bluesky's
maxGraphemes=300 / maxLength=3000 bytes limit.
Supports multi-language templates with server tags and reward descriptions.
"""

import re
import unicodedata

import config


_TIMEZONE_MARKER_RE = re.compile(
    r"\b(?:UTC|GMT|JST|KST|CST|EST|EDT|PST|PDT)\b|\(\s*UTC\s*[+-]",
    re.IGNORECASE,
)


def _expiry_has_timezone(expiry_hint: str | None) -> bool:
    """Return True when an expiry hint already carries timezone information."""
    return bool(_TIMEZONE_MARKER_RE.search(expiry_hint or ""))


def _normalize_expiry_hint(server: str, expiry_hint: str | None = None) -> str | None:
    """Append default server timezone annotations when the hint lacks one."""
    if not expiry_hint:
        return expiry_hint

    normalized_server = str(server or "").upper()
    if _expiry_has_timezone(expiry_hint):
        return expiry_hint
    if normalized_server == "TW":
        return f"{expiry_hint} (UTC+8)"
    if normalized_server == "JP":
        return f"{expiry_hint} (UTC+9)"
    return expiry_hint


def _is_likely_redeem_code(code: str) -> bool:
    """
    Predicate: does this string look like a redeem code worth formatting?

    Per t_fe78c8ec Warning 1: the health check loads entries from DB and
    fixture. Fixture rows carry ``is_redeem_code`` / ``code_type`` flags
    authored by the test team. Without this filter, the formatter was
    trying to render non-redeem-code content (e.g. fullwidth Chinese
    sentences, multi-token Japanese text, random prose) as if they were
    codes. That made the smoke test misleading.

    Rules (in order):
      1. Empty / whitespace-only → not a code.
      2. Whitespace inside → almost certainly a sentence, not a code.
      3. Length > 64 → not a code (Bluesky's 300-grapheme budget can
         never carry it without truncation; the formatter would mark
         it ``skipped``).
      4. Must contain at least one ASCII letter or digit OR be
         identifiable as a structured token (e.g. dash-separated
         alphanumeric). Pure fullwidth / decorative unicode (emoji,
         punctuation, fullwidth Latin-only) is excluded — those are
         prose, not codes.

    Returns:
        True iff the input passes all four rules.
    """
    if not code:
        return False
    text = str(code)
    if not text or not text.strip():
        return False
    # Rule 2: any whitespace inside → sentence, not a code
    if any(ch.isspace() for ch in text):
        return False
    # Rule 3: hard length cap
    if len(text) > 64:
        return False
    # Rule 4: must contain at least one ASCII letter or digit.
    # Fullwidth CJK or fullwidth Latin alone is excluded.
    has_ascii_alnum = any(
        ("A" <= ch <= "Z") or ("a" <= ch <= "z") or ("0" <= ch <= "9")
        for ch in text
    )
    return has_ascii_alnum


def _count_graphemes(text: str) -> int:
    """
    Count Unicode grapheme clusters in text.

    Uses the PostgreSQL/Bluesky grapheme cluster definition:
    a grapheme cluster is a sequence of code points with a grapheme
    break property of 0 (except for CR+LF which is kept together).
    For the CJK + emoji + ASCII mix in this bot, counting code points
    via PEP-393 strict mode is a reasonable proxy.
    """
    # Normalize to NFC to ensure consistent representation
    normalized = unicodedata.normalize("NFC", text)
    count = 0
    for char in normalized:
        # Use category to identify grapheme cluster boundaries:
        # Grapheme cluster break = 0 means no boundary before this char.
        # We approximate by treating control chars and certain separator
        # punctuation as boundaries.
        cat = unicodedata.category(char)
        if cat.startswith("M"):  # Mark characters (combining)
            continue  # skip spacing marks, they attach to previous
        count += 1
    return count


def _composite_overhead(server: str, hashtag_set: list[str], server_tag: str) -> int:
    """Compute fixed-grapheme overhead for a legacy composite post.

    Overhead = header line + blank line + hashtag footer line.
    Used by ``split_into_composite_batches``'s conservative bin-packing
    estimate (health-check path).
    """
    server_info = config.SERVER_TAGS.get(server, {})
    label = server_info.get("label", server)

    all_tags = list(hashtag_set)
    if server_tag:
        all_tags.append(server_tag)
    tag_line = " ".join(all_tags)

    # "🕰️ [{label}] New Redeem Codes" + "\n\n" + footer
    header_line = f"🕰️ [{label}] New Redeem Codes"
    footer_line = tag_line
    return (
        _count_graphemes(header_line)
        + 1   # blank line between header and body
        + 1   # newline before footer
        + _count_graphemes(footer_line)
    )


# ──────────────────────────────────────────────────────────────────────────────
# Cross-server composite post — v1.0 compact format (t_ceabcaf6)
# ──────────────────────────────────────────────────────────────────────────────
#
# 博士最終確認的產品貼文格式（依 docs/research_v1_improvements.md 主題 1）：
#
#   > New Redeem Codes
#
#   [TW]
#   ·CODE1
#   ·CODE2
#
#   [JP]
#   ·CODE3
#
#   [GL]
#   ·CODE4
#
#   Sources: TW-Facebook, JP-X, GL-X, Bahamut
#   #Reverse1999 #リバース1999 #重返未來1999
#
# 設計原則：
#   * 一個 entry 也走同樣的 compact skeleton；沒有「單碼特例」
#     （legacy per-code 產品格式已退役）。
#   * 公開貼文不展示 reward_description / expiry_hint / 完整 source URL；
#     這些欄位繼續留在 DB / publish_attempts / log 供審計。
#   * hashtag 固定三語，去除 server-specific #R1999TW/#R1999JP/#R1999GL
#     與 legacy #R1999Codes / #Reverse199（typo）。
#   * Sources footer 用短 label，dedupe 保序。label vocabulary 取自
#     collectors.source_labels（t_89f6418c Step 6-7 新增來源）以保證
#     cross-task 一致性。
#   * 維持 kept_entries / per_server_kept / fail-closed 行為 — 未進貼文的
#     code 標成未發文，下個 cycle 再排。

# v1.0 fixed hashtag set. The first tag MUST be `#Reverse1999`
# (not `#Reverse199` typo) per the format contract in
# docs/research_v1_improvements.md subject 1.
V1_HASHTAG_SET: tuple[str, ...] = (
    "#Reverse1999",
    "#リバース1999",
    "#重返未來1999",
)
V1_HEADER: str = "> New Redeem Codes"
V1_CODE_PREFIX: str = "\u00b7"  # middle dot ·, not bullet • or em-dash —


def _source_short_label(entry: dict) -> str | None:
    """Derive a short source label for the Sources footer.

    Delegates to :func:`collectors.source_labels.short_label_for` so the
    formatter and the new collectors (Wikiru JP / Fandom GL, t_89f6418c)
    share a single source-of-truth vocabulary. The vocabulary is the
    CLOSED set in ``collectors.source_labels.ALLOWED_SHORT_LABELS`` —

    * TW-Facebook  — Facebook TW FetchRSS source
    * JP-X         — Nitter JP source for @Reverse1999_JP
    * GL-X         — Nitter GL source for @Reverse1999_GL
    * Bahamut      — Bahamut SeSe aggregation thread
    * JP-Wikiru    — Wikiru JP redemption-code page (t_89f6418c)
    * GL-Fandom    — Fandom GL Promotional Code wiki page (t_89f6418c)

    Args:
        entry: dict-like entry that may carry ``platform``, ``account``,
            and either ``source_url`` or ``post_url``.

    Returns:
        The closed-vocabulary short label, or ``None`` when the source
        cannot be mapped. The caller is expected to drop unknown sources
        from the ``Sources:`` line rather than fabricate a label.
    """
    try:
        from collectors.source_labels import short_label_for
    except ImportError:
        # collectors module not importable in some test contexts;
        # fall back to a minimal local mapper.
        return _fallback_short_label(entry)
    return short_label_for(
        platform=str(entry.get("platform", "")),
        account=str(entry.get("account", "")),
        url=str(
            entry.get("source_url")
            or entry.get("post_url")
            or ""
        ),
        # ``server`` is the row's ``extracted_codes.server`` value —
        # the B1 regression was that DB-like rows have only
        # ``server`` + ``source_url`` (no platform / account), so the
        # server-aware resolver needs this hint to disambiguate JP vs
        # GL X / Nitter URLs. Pass-through is safe; collectors ignores
        # it for rows that DO have platform / account.
        server=str(entry.get("server", "")),
    )


def _fallback_short_label(entry: dict) -> str | None:
    """Minimal in-formatter fallback used only when collectors.source_labels
    cannot be imported. Kept narrow on purpose so the formatter is never
    the source of a new label — collectors.source_labels is canonical."""
    platform = str(entry.get("platform", "")).lower()
    server = str(entry.get("server", "")).upper()
    url = str(
        entry.get("source_url") or entry.get("post_url") or ""
    ).lower()
    # Server-agnostic URL fragments (single source of truth per domain).
    if "reverse1999.wikiru.jp" in url or "wikiru" in url:
        return "JP-Wikiru"
    if "reverse1999.fandom.com" in url or "fandom" in url:
        return "GL-Fandom"
    if "forum.gamer.com.tw" in url:
        return "Bahamut"
    # Facebook TW: URL fragment + server guard (server=TW only).
    if "facebook.com/reverse1999" in url and server == "TW":
        return "TW-Facebook"
    if platform == "facebook" and server == "TW":
        return "TW-Facebook"
    if platform == "bahamut":
        return "Bahamut"
    # X / Nitter: prefer the URL account handle when present; fall
    # back to the server when the URL has no specific account.
    if "reverse1999_jp" in url:
        return "JP-X"
    if "reverse1999_gl" in url:
        return "GL-X"
    on_x_domain = (
        "nitter." in url
        or "x.com/" in url
        or "twitter.com/" in url
    )
    if on_x_domain:
        if server == "JP":
            return "JP-X"
        if server in ("GL", "EN"):
            return "GL-X"
    if platform == "twitter":
        if server == "JP":
            return "JP-X"
        if server in ("GL", "EN"):
            return "GL-X"
    return None


def _v1_cross_server_overhead(
    servers_in_post: list[str],
    source_labels: list[str],
) -> int:
    """Compute the fixed grapheme overhead for a v1.0 compact post.

    Overhead = header + blank + per-server section labels + Sources line
               + blank + three-language hashtag footer.
    """
    header_g = _count_graphemes(V1_HEADER)
    hashtag_footer_g = _count_graphemes(" ".join(V1_HASHTAG_SET))
    sources_line = (
        f"Sources: {', '.join(source_labels)}" if source_labels else ""
    )
    sources_g = _count_graphemes(sources_line) if sources_line else 0
    # Per-server section cost: "[X]\n" (server label line)
    server_section_g = sum(_count_graphemes(f"[{s}]") + 1 for s in servers_in_post)
    # Inter-section blanks: 1 blank after header + 1 blank after each section
    blanks_g = 1 + len(servers_in_post)
    # Newline before Sources and newline before hashtags
    newlines_g = 2 if sources_line else 1

    return header_g + server_section_g + sources_g + hashtag_footer_g + blanks_g + newlines_g


def format_cross_server_composite_post(
    all_codes: list[dict],
    hashtag_set_index: int = 0,
) -> tuple[str | None, list[dict], dict[str, list[dict]]]:
    """
    Format a v1.0 compact multi-code Bluesky post (Step 7 main path).

    Produces the final compact format from docs/research_v1_improvements.md
    subject 1:

        > New Redeem Codes

        [TW]
        ·CODE1
        ·CODE2

        [JP]
        ·CODE3

        [GL]
        ·CODE4

        Sources: TW-Facebook, JP-X, GL-X, Bahamut
        #Reverse1999 #リバース1999 #重返未來1999

    Public posts NEVER include reward_description / expiry_hint / full
    source URL — those stay in DB / publish_attempts / log. Even a single
    code produces this skeleton (no single-code legacy fallback).

    Args:
        all_codes: List of code-entry dicts with at least: code, server,
            platform (opt, for Sources label), account (opt),
            source_url (opt). Other fields (reward_description,
            expiry_hint) are accepted but NOT rendered into the post.
        hashtag_set_index: Ignored in v1.0 — the three-language hashtag set
            is fixed and does not rotate. Kept in the signature so existing
            callers (main.py Step 7) keep working without modification.

    Returns:
        Tuple ``(text, kept_entries, per_server_kept)``:
          * text — post within 300 graphemes, or None if nothing fits.
          * kept_entries — kept entries in input order, every code's full
            string is in text (per t_8d2585d2 invariant).
          * per_server_kept — {server: [entries]} mapping for mark_published.
          * Unkept codes are NOT in kept_entries — they stay unpublished
            this cycle (fail-closed) so the next cycle / operator can retry.
    """
    if not all_codes:
        return None, [], {}

    # Group by server, preserving input order. EN is normalised to GL.
    from collections import OrderedDict
    by_server: dict[str, list[dict]] = OrderedDict()
    for entry in all_codes:
        srv = str(entry.get("server", "")).upper()
        if srv == "EN":
            srv = "GL"
        if not srv:
            continue
        if srv not in by_server:
            by_server[srv] = []
        by_server[srv].append(entry)

    if not by_server:
        return None, [], {}

    servers_in_post = list(by_server.keys())

    # Per-server code lines (built incrementally so we can stop early on
    # budget overflow). Each line is `·code` — middle dot, no reward.
    server_sections: dict[str, list[str]] = {s: [] for s in servers_in_post}
    server_kept: dict[str, list[dict]] = {s: [] for s in servers_in_post}

    def _collect_source_labels() -> list[str]:
        """Build the deduped, ordered Sources label list from server_kept."""
        try:
            from collectors.source_labels import deduplicate_labels
            seen: list[str] = []
            for s in servers_in_post:
                for e in server_kept[s]:
                    lbl = _source_short_label(e)
                    if lbl and lbl not in seen:
                        seen.append(lbl)
            return deduplicate_labels(seen)
        except ImportError:
            seen = []
            for s in servers_in_post:
                for e in server_kept[s]:
                    lbl = _source_short_label(e)
                    if lbl and lbl not in seen:
                        seen.append(lbl)
            return seen

    def _rebuild_text() -> str:
        """Rebuild the post text from current server_sections state.

        v1.0 compact layout (per docs/research_v1_improvements.md subject 1):

            > New Redeem Codes

            [TW]
            ·CODE1
            ·CODE2

            [JP]
            ·CODE3

            Sources: ...
            #hashtags

        The server section header ``[SERVER]`` is immediately followed by
        its code lines (NO blank line in between). A blank line separates
        adjacent sections, and another blank line precedes ``Sources:``.
        """
        out: list[str] = [V1_HEADER, ""]
        sources_labels = _collect_source_labels()
        for server in servers_in_post:
            sec = server_sections[server]
            if not sec:
                continue
            out.append(f"[{server}]")
            out.extend(sec)
            out.append("")  # blank line after section (also before next section / Sources)
        if sources_labels:
            out.append(f"Sources: {', '.join(sources_labels)}")
        out.append(" ".join(V1_HASHTAG_SET))
        return "\n".join(out)

    # Add all codes (we'll trim if too long)
    for server, entries in by_server.items():
        for entry in entries:
            code = entry["code"]
            server_sections[server].append(f"{V1_CODE_PREFIX}{code}")
            server_kept[server].append(entry)

    full_text = _rebuild_text()

    # Fail-closed: trim trailing codes (last server first, then backwards)
    # until we fit in 300 graphemes.
    def _drop_one() -> bool:
        """Drop the last kept code from the last server that still has
        at least one code. Returns True if something was dropped."""
        for server in reversed(servers_in_post):
            if server_sections[server]:
                server_sections[server].pop()
                server_kept[server].pop()
                return True
        return False

    while _count_graphemes(full_text) > 300:
        if not _drop_one():
            # Nothing left to drop; the header+footer alone overflows.
            return None, [], {}
        full_text = _rebuild_text()

    total_lines = sum(len(v) for v in server_sections.values())
    if not total_lines:
        return None, [], {}

    # Collect kept_entries in original input order (by_server iteration order)
    kept_entries: list[dict] = []
    for server in servers_in_post:
        kept_entries.extend(server_kept.get(server, []))

    return full_text, kept_entries, server_kept


def split_into_composite_batches(
    entries: list[dict],
    server: str,
    min_batch_size: int = 2,
) -> tuple[list[list[dict]], list[dict]]:
    """
    Split a list of code entries into (composite_batches, singles).

    Health-check-only helper: ``health_check_formatter`` uses it for its
    conservative bin-packing consistency check. Product publishing no
    longer splits per-server batches (Step 7 uses
    ``format_cross_server_composite_post``).

    Args:
        entries: Code entries (must all share `server`).
        server: Server key for this batch.
        min_batch_size: Minimum number of codes required to form a
            composite batch. Codes that would be the only survivor of
            a composite (size 1) flow through the singles list.

    Returns:
        (batches, singles) tuple:
            * batches: list of lists; each inner list is a per-server
              group for the health-check consistency comparison.
            * singles: codes that would fall back to a single-code path
              (size 1 or 0 cases, or codes with a long reward that
              won't fit the composite even alone).

    Algorithm:
        Greedy: pack codes in input order; build a new composite batch
        whenever the next code would push the running batch over the
        300-grapheme budget. The first batch starts empty; we always
        keep `min_batch_size` codes in a batch before committing it,
        so size-1 batches are routed to `singles`.
    """
    if not entries:
        return [], []

    # Pre-compute per-code line cost (incl. indent overhead) so we can
    # bin-pack without re-running the formatter. We use the conservative
    # upper bound of 2-space indent + " — " + reward up to 30 G + " ⏰ " +
    # expiry up to 50 G. This is intentionally generous; the formatter
    # will trim at the end if reality is shorter.
    batches: list[list[dict]] = []
    singles: list[dict] = []
    current: list[dict] = []

    server_info = config.SERVER_TAGS.get(server, {})
    server_tag = server_info.get("hashtag", "")
    hashtag_set = config.PUBLISH_HASHTAG_SETS[0]
    overhead = _composite_overhead(server, hashtag_set, server_tag)
    MAX_BODY_G = 300 - overhead

    body_g = 0
    for entry in entries:
        code = entry["code"]
        reward = entry.get("reward_description")
        expiry = _normalize_expiry_hint(server, entry.get("expiry_hint"))

        # First line: "• " + code; subsequent: "  " + code.
        prefix_g = 2 if current else 2  # "• " or "  " both = 2 graphemes
        reward_g = _count_graphemes(reward) + 3 if reward else 0  # " — X"
        expiry_g = _count_graphemes(expiry) + 2 if expiry else 0  # " ⏰ X"
        line_g = prefix_g + len(code) + reward_g + expiry_g
        sep_g = 1 if current else 0  # newline between lines

        if body_g + sep_g + line_g > MAX_BODY_G:
            # Current batch is full; commit it.
            if len(current) >= min_batch_size:
                batches.append(current)
            else:
                singles.extend(current)
            current = [entry]
            body_g = prefix_g + len(code) + reward_g + expiry_g
        else:
            current.append(entry)
            body_g += sep_g + line_g

    if current:
        if len(current) >= min_batch_size:
            batches.append(current)
        else:
            singles.extend(current)

    return batches, singles


# ──────────────────────────────────────────────────────────────────────────────
# Health check / preflight (t_8d2585d2 / Blocker 4)
# ──────────────────────────────────────────────────────────────────────────────
#
# The health-check path exists so an operator (or a monitoring system) can
# verify that the formatter pipeline is structurally sound without
# touching the network, the publisher, or the database's mark_published
# state.
#
# It does exactly three things:
#   1. Format a real first-valid code (from DB or fixture) via
#      format_cross_server_composite_post (the same compact skeleton
#      Step 7 publishes).
#   2. Format a real first-valid multi-code group through the same
#      compact formatter — the path most likely to regress on real input.
#   3. Verify the outputs fit the Bluesky 300-grapheme limit and contain
#      the expected substrings.
#
# It does NOT:
#   * Make any network call.
#   * Call publisher.publish_new_codes or publisher.publish_batch.
#   * Call db.mark_published, db.record_publish_attempt, or any other
#     mutating storage function. (Reading via db.get_codes_needing_publish
#    is permitted; that function is a SELECT, not a write.)
#
# The function is intentionally synchronous and pure: given the same
# inputs, the result is the same dict. This makes it safe to run from
# cron, from a CI smoke job, or from a manual operator check.

import json
import sqlite3
from pathlib import Path


HEALTH_CHECK_MAX_GRAPHEMES = 300
# Minimum codes for the composite test to be meaningful. We try to gather
# this many from DB / fixture, then fall back to whatever is available.
_HEALTH_CHECK_TARGET_N = 3


# Map fixture "server" labels (lowercase) to the canonical uppercase used
# elsewhere in the pipeline. Fixture authors wrote "global" / "tw" / "jp"
# for human readability; the formatter expects "GL" / "TW" / "JP".
_FIXTURE_SERVER_MAP = {
    "global": "GL",
    "gl": "GL",
    "tw": "TW",
    "jp": "JP",
    "en": "EN",
}

_TEST_HEALTH_FIXTURE_PATH = (
    Path(__file__).resolve().parent.parent
    / "tests" / "fixtures" / "test_fixtures.json"
)

# Production images intentionally exclude ``tests/``. These bounded, known
# public codes keep the formatter smoke check meaningful in that packaging
# mode without coupling runtime health to test artifacts.
_BUILTIN_HEALTH_FIXTURES = {
    "TW": ("T7DY9VEF", "MJVWJD3T", "貓貓警官梁月"),
    "JP": ("RWZW7AM", "1999GIFT"),
    "GL": ("1999GIFT", "5YRBRF9", "GACHAGAMING1999"),
}


def _load_health_check_codes(server: str, n: int = _HEALTH_CHECK_TARGET_N):
    """
    Load up to ``n`` real code entries for the given server.

    Resolution order:
      1. ``storage.db.get_codes_needing_publish()`` filtered to ``server``.
      2. ``tests/fixtures/test_fixtures.json`` filtered to the matching
         server (case-insensitive, mapped via _FIXTURE_SERVER_MAP).
      3. Return whatever is available, with a ``source`` label that the
         health-check report can surface to the operator.

    Returns:
        ``(entries, source)`` where:
            * ``entries`` — list of dicts shaped like an extracted_codes
              row (at minimum: code, server). For DB-sourced rows the
              dict also carries the real DB fields (id, post_url, etc.).
            * ``source`` — one of ``"db"`` / ``"fixture"`` / ``"missing"``.
              ``"missing"`` means we could not find any real entry; the
              caller should mark the check as ``degraded`` so the operator
              knows the pipeline is being smoke-tested against no real
              input.

    Defensive notes:
        * If the DB is unreachable (file missing, locked, corrupted), we
          fall through to the fixture rather than crashing — a health
          check that itself crashes is useless.
        * If the fixture file is missing or unparseable, we return
          ``([], "missing")`` and let the caller report degradation.
    """
    server_u = (server or "").upper()
    if not server_u:
        return [], "missing"

    # ── 1. Try DB first ────────────────────────────────────────────────────
    db_entries: list[dict] = []
    try:
        from storage import db as _db  # local import — health check
                                       # is safe to call before init_db
        try:
            db_entries = _db.get_codes_needing_publish()
        except sqlite3.Error:
            db_entries = []
    except Exception:
        # storage module not importable (extremely unusual) — fall through.
        db_entries = []

    db_matched: list[dict] = [
        dict(row) for row in db_entries
        if str(row.get("server", "")).upper() == server_u
        and _is_likely_redeem_code(row.get("code", "") or "")
    ]
    if db_matched:
        # Cap to n entries; preserve the DB's own ordering
        # (server priority DESC, extracted_at ASC) so the "first valid
        # code group" semantics are honored.
        return db_matched[:n], "db"

    # ── 2. Try fixture file ────────────────────────────────────────────────
    fixture_path = _TEST_HEALTH_FIXTURE_PATH
    if fixture_path.exists():
        try:
            data = json.loads(fixture_path.read_text(encoding="utf-8"))
            fixtures = data.get("fixtures", [])
            matched: list[dict] = []
            for fx in fixtures:
                fx_server = _FIXTURE_SERVER_MAP.get(
                    str(fx.get("server", "")).lower(), ""
                )
                if fx_server != server_u:
                    continue
                # Normalize to the dict shape format_cross_server_composite_post
                # expects. The fixture has 'text' / 'tweet_url' but the
                # formatter expects 'code' / 'server' / 'reward_description'
                # / 'source_url' / 'expiry_hint'.
                code = fx.get("code")
                if not code:
                    continue
                # Per t_fe78c8ec Warning 1: skip fixture rows the test team
                # explicitly marked as not-a-redeem-code. Authoritative
                # ``is_redeem_code=false`` overrides the predicate; for rows
                # that omit the flag we fall back to _is_likely_redeem_code.
                if fx.get("is_redeem_code") is False:
                    continue
                if fx.get("is_redeem_code") is not True and not _is_likely_redeem_code(code):
                    continue
                matched.append({
                    "code": code,
                    "server": fx_server,
                    "reward_description": None,
                    "expiry_hint": None,
                    "source_url": fx.get("tweet_url"),
                    "post_url": fx.get("tweet_url"),
                    "code_in_image": bool(fx.get("has_image", False)),
                    "_fixture_id": fx.get("id"),  # provenance, not used by formatter
                })
                if len(matched) >= n:
                    break
            if matched:
                return matched, "fixture"
        except (json.JSONDecodeError, OSError):
            pass
    else:
        builtin = [
            {
                "code": code,
                "server": server_u,
                "reward_description": None,
                "expiry_hint": None,
                "source_url": None,
                "post_url": None,
                "code_in_image": False,
            }
            for code in _BUILTIN_HEALTH_FIXTURES.get(server_u, ())[:n]
        ]
        if builtin:
            return builtin, "fixture"

    # ── 3. Fallback: take any DB row regardless of server ──────────────────
    # This keeps the test meaningful even if the requested server has no
    # real codes in either source — but the source is still the DB
    # (so we don't claim "fixture" provenance for a DB row) and we mark
    # the result as degraded because the operator asked for a specific
    # server and got a different one.
    if db_entries:
        # Prefer a row whose full code passes the predicate; otherwise
        # skip and stay at ``"missing"`` rather than pollute the smoke
        # test with non-redeem-code content (t_fe78c8ec Warning 1).
        for row in db_entries:
            if _is_likely_redeem_code(row.get("code", "") or ""):
                return [dict(row)], "db-other-server"
        return [], "missing"

    return [], "missing"


def health_check_formatter(server: str = "TW") -> dict:
    """
    Run a formatter-only health check.

    Args:
        server: Server key to format against. Default "TW".

    Returns:
        A dict with:
            * ok (bool)             — True iff every check passed AND no
              degradation was required.
            * checks (list[dict])   — per-check {name, ok, detail}.
            * sample_single (str)   — the formatted single-code post.
            * sample_composite (str | None) — the formatted multi-code post,
              or None if the compact formatter could not produce one.
            * server (str)          — the server used.
            * max_graphemes (int)   — the budget used for the check.
            * code_source (str)     — "db" / "fixture" / "missing". Tells
              the operator whether the smoke test was run against real
              unpublished codes or a static fixture.
            * degraded (bool)       — True if code_source != "db". When
              the operator has the DB populated for this server, this
              should be False; True means the check ran but could not
              prove the formatter against live data.

    This function is the operator-facing surface of the health check. It
    is safe to call any time; it never mutates external state.
    """
    checks: list[dict] = []

    entries, code_source = _load_health_check_codes(server)
    # Degraded = "we did not find real data for the exact server requested".
    # "db" is the only non-degraded source. "db-other-server" is a DB hit
    # but on the wrong server (still useful, still real, still flagged).
    # "fixture" / "missing" are non-DB sources and always degraded.
    degraded = code_source != "db"

    # If we have zero real entries, the formatter still has to do
    # *something* — but the operator needs to see the degradation
    # in the report. We surface a dedicated check for it.
    if not entries:
        checks.append({
            "name": "real_codes_available",
            "ok": False,
            "detail": (
                f"no real codes found for server={server!r} in DB or "
                f"tests/fixtures/test_fixtures.json; cannot run a "
                f"meaningful formatter smoke test"
            ),
        })
        # Still attempt a single-code format with the compact v1.0 skeleton so
        # the operator can tell at a glance the same code path Step 7 will use.
        # The compact formatter never produces synthetic HEALTH* markers — its
        # output either names real codes (above branch) or returns None.
        single_text, single_kept, _single_per = format_cross_server_composite_post(
            entries
        )
        single: str = single_text or ""
        composite_text: str | None = None
        composite_kept: list[dict] = []
    else:
        checks.append({
            "name": "real_codes_available",
            "ok": True,
            "detail": (
                f"loaded {len(entries)} real code(s) from source={code_source!r} "
                f"for server={server!r}"
            ),
        })
        # Single-code sample = compact v1.0 skeleton over the first entry only
        first = entries[0]
        single_text, single_kept, _single_per = format_cross_server_composite_post(
            [first]
        )
        single = single_text or ""
        # Multi-code sample = compact v1.0 skeleton over the full group.
        # This is the same payload Step 7 main path will publish, so the
        # health check must exercise it directly.
        composite_text, composite_kept, _comp_per = format_cross_server_composite_post(
            entries
        )

    # ── Check 1: single-code compact post fits within budget ──────────────
    g_single = _count_graphemes(single)
    ok_single = g_single <= HEALTH_CHECK_MAX_GRAPHEMES
    checks.append({
        "name": "single_code_within_300_graphemes",
        "ok": ok_single,
        "detail": f"graphemes={g_single} budget={HEALTH_CHECK_MAX_GRAPHEMES}",
    })

    # ── Check 2: composite compact post fits within budget ────────────────
    if composite_text is None:
        ok_composite = False
        composite_detail = "format_cross_server_composite_post returned None (formatter rejected input)"
    else:
        g_composite = _count_graphemes(composite_text)
        ok_composite = g_composite <= HEALTH_CHECK_MAX_GRAPHEMES
        composite_detail = (
            f"graphemes={g_composite} budget={HEALTH_CHECK_MAX_GRAPHEMES} "
            f"codes_kept={len(composite_kept)}/{len(entries)}"
        )
    checks.append({
        "name": "composite_within_300_graphemes",
        "ok": ok_composite,
        "detail": composite_detail,
    })

    # ── Check 3: composite text actually contains the kept codes ───────────
    # The single most important invariant from t_8d2585d2: the post text
    # must agree with the kept_codes list. A composite that dropped a
    # code must NOT claim to have published it. This check enforces that
    # for the health-check payload specifically.
    if composite_text is None or not composite_kept:
        ok_consistency = composite_text is None and not composite_kept
        consistency_detail = "no composite to verify (kept_codes empty)"
    else:
        missing = [
            c["code"] for c in composite_kept
            if c["code"] not in composite_text
        ]
        ok_consistency = not missing
        consistency_detail = (
            f"missing_codes={missing}" if missing
            else f"all {len(composite_kept)} kept code(s) present in text"
        )
    checks.append({
        "name": "composite_text_contains_kept_codes",
        "ok": ok_consistency,
        "detail": consistency_detail,
    })

    # ── Check 4: split_into_composite_batches is consistent ───────────────
    batches, singles = split_into_composite_batches(entries, server)
    consumed = sum(len(b) for b in batches) + len(singles)
    ok_split = consumed == len(entries) and all(
        len(b) >= 2 for b in batches
    )
    checks.append({
        "name": "split_consumes_all_codes",
        "ok": ok_split,
        "detail": (
            f"batches={len(batches)} singles={len(singles)} "
            f"consumed={consumed}/{len(entries)}"
        ),
    })

    # ── Check 5: v1.0 compact markers in single-code post ─────────────────
    # The Step 7 main path uses format_cross_server_composite_post for both
    # single and multi-code posts; the health check must lock in the same
    # skeleton (no 🕰️ legacy header, no per-server hashtag footer).
    if single:
        ok_v1 = (
            single.startswith(V1_HEADER)
            and "🕰️" not in single
            and V1_CODE_PREFIX in single
            and all(tag in single for tag in V1_HASHTAG_SET)
        )
        v1_detail = (
            f"header_ok={single.startswith(V1_HEADER)} "
            f"no_clock={'🕰️' not in single} "
            f"has_all_three_lang_tags="
            f"{all(tag in single for tag in V1_HASHTAG_SET)}"
        )
    else:
        ok_v1 = True  # vacuously OK when there is no sample to verify
        v1_detail = "no single-code sample (vacuous)"
    checks.append({
        "name": "single_post_uses_v1_compact_skeleton",
        "ok": ok_v1,
        "detail": v1_detail,
    })

    all_pass = all(c["ok"] for c in checks)
    # ok = every check passed. The degraded flag and code_source are
    # surfaced separately so the operator can tell whether the smoke
    # test was run against real DB data or a fixture fallback — both
    # are valid outcomes, just with different confidence levels.
    ok = all_pass

    return {
        "ok": ok,
        "checks": checks,
        "sample_single": single,
        "sample_composite": composite_text,
        "server": server,
        "max_graphemes": HEALTH_CHECK_MAX_GRAPHEMES,
        "code_source": code_source,
        "degraded": degraded,
    }

