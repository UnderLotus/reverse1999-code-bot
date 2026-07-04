"""
R1999 Code Bot v2 — Source short-label vocabulary.

This module is the single source of truth for translating the per-post
``platform`` + ``account`` + ``url`` triple into the short labels that
the public-facing ``Sources:`` footer uses.

The list of allowed short labels is intentionally CLOSED. Per
``docs/research_v1_improvements.md`` §「綜合實作建議 Step 7」:

  > source footer 的預算要固定上限。建議 source label vocabulary 限定在短
  > 集合：``TW-Facebook``、``JP-X``、``GL-X``、``Bahamut``、``JP-Wikiru``、
  > ``GL-Fandom``。不要使用任意 domain 或完整 title；否則 formatter 會
  > 因來源字串漂移而出現不可預期超限。

If a new source appears and the formatter is asked to render a label
that is not in the closed set, the lookup returns ``None`` and the
caller is expected to fail closed — i.e. NOT fabricate a label from
the URL domain. The pipeline guarantee is that the ``Sources:`` line
is always drawn from this table; no inference is allowed.

Vocabulary (closed set)
-----------------------
* ``TW-Facebook`` — Facebook TW FetchRSS source (legacy collector)
* ``JP-X``        — Nitter JP source for ``@Reverse1999_JP``
* ``GL-X``        — Nitter GL source for ``@Reverse1999_GL``
* ``Bahamut``     — Bahamut SeSe redemption-code aggregation thread
* ``JP-Wikiru``   — Wikiru JP redemption-code page (``t_89f6418c``)
* ``GL-Fandom``   — Fandom GL ``Promotional_Code`` wiki page
                    (``t_89f6418c``)

The mapping is keyed by the (platform, account) pair returned by each
collector so the formatter can look it up directly from a stored
``raw_posts`` row's ``platform`` / ``account`` columns. URL is also
checked as a defense-in-depth tiebreaker (e.g. to keep ``JP-Wikiru``
distinct from any future generic ``wikiru`` platform).

The intent is to give the public post contract a stable, audit-able
label set. If a future source needs to be added, add it here AND in
the formatter's allowed-vocabulary test.
"""

from __future__ import annotations

import re
from typing import Optional


# ── Closed vocabulary ────────────────────────────────────────────────────────

#: Tuple of all legal short labels. Keep alphabetical for readability.
ALLOWED_SHORT_LABELS: tuple[str, ...] = (
    "Bahamut",
    "GL-Fandom",
    "GL-X",
    "JP-Wikiru",
    "JP-X",
    "TW-Facebook",
)

#: Reverse index: (platform, account) → short label.
#: The ``account`` field is checked case-insensitively (most accounts are
#: like ``@Reverse1999_GL``); the keys below are stored upper-case for
#: unambiguous matching.
_LOOKUP_BY_PLATFORM_ACCOUNT: dict[tuple[str, str], str] = {
    # Facebook TW (FetchRSS)
    ("facebook", "REVERSE1999_TW_FACEBOOK"): "TW-Facebook",
    ("facebook", "@REVERSE1999_TW"): "TW-Facebook",
    # Nitter JP / GL (Twitter RSS)
    ("twitter", "@REVERSE1999_JP"): "JP-X",
    ("twitter", "@REVERSE1999_GL"): "GL-X",
    # Bahamut forum thread
    ("bahamut", "兌換碼集中串"): "Bahamut",
    # Wikiru JP redemption-code page
    ("wikiru_jp", "WIKIRU_JP"): "JP-Wikiru",
    # Fandom GL Promotional Code page
    ("fandom_gl", "FANDOM_GL"): "GL-Fandom",
}

#: Reverse index by URL fragment. Used as a fallback when the platform /
#: account pair is missing or unfamiliar. Kept narrow on purpose: a
#: match here is a strong signal of the source.
#:
#: ``nitter.<tld>`` and ``x.com`` / ``twitter.com`` are intentionally
#: ABSENT here — those matchers are server-ambiguous (both the JP and GL
#: X accounts live on the same domains), so a match without a server
#: hint would always default to one server and silently mislabel the
#: other. The server-aware resolver :func:`_resolve_label_from_db_like`
#: handles those URLs using the row's ``server`` field.
_LOOKUP_BY_URL_FRAGMENT: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"forum\.gamer\.com\.tw", re.IGNORECASE), "Bahamut"),
    (re.compile(r"reverse1999\.wikiru\.jp", re.IGNORECASE), "JP-Wikiru"),
    (re.compile(r"reverse1999\.fandom\.com", re.IGNORECASE), "GL-Fandom"),
    (re.compile(r"facebook\.com/Reverse1999", re.IGNORECASE), "TW-Facebook"),
)


#: Known X / Nitter account handles per server. Used by
#: :func:`_resolve_label_from_db_like` to disambiguate URLs that match
#: a generic X-family domain but don't carry an explicit account.
_OFFICIAL_X_HANDLES: dict[str, tuple[str, ...]] = {
    "JP": ("reverse1999_jp",),
    "GL": ("reverse1999_gl",),
    "EN": ("reverse1999_gl",),  # EN is normalized to GL at the formatter boundary
}


def _resolve_label_from_db_like(url: str, server: str) -> Optional[str]:
    """
    Server-aware URL resolution for DB-like rows (no platform / account).

    ``db.get_unpublished_codes()`` returns ``SELECT ec.*, rp.url as
    post_url`` from ``extracted_codes`` + ``raw_posts``. The join
    surfaces the URL but not the ``raw_posts.platform`` / ``account``
    columns, so a Step 7 entry carries only ``id``, ``code``,
    ``server``, ``source_url`` / ``post_url`` (and any other columns
    on ``extracted_codes``). That is enough to recover the closed
    ``Sources:`` label as long as we combine the URL with the row's
    ``server`` field.

    The resolution is fully deterministic and stays inside the closed
    vocabulary. Order of checks (most specific first):

      1. **Account handle in URL** — if the URL's path contains a known
         official X account (``Reverse1999_JP`` / ``Reverse1999_GL``),
         the label is determined by that handle. Server is used as a
         consistency check: a URL whose handle is JP must also have
         ``server=JP`` (and likewise for GL); if the row is somehow
         inconsistent the URL handle still wins because it is the
         actual source of the post.
      2. **Wikiru / Fandom / Bahamut** — server-agnostic domain
         fragments. Each maps to a single label regardless of server.
      3. **Facebook TW** — ``facebook.com/Reverse1999`` + server=TW
         is the only Facebook source in scope. (The URL fragment is
         also in ``_LOOKUP_BY_URL_FRAGMENT``; the server guard here
         is what prevents a stray Facebook URL with a wrong server
         from getting a label.)
      4. **Generic X / Nitter** — if the URL is on a generic X-family
         domain (no specific account in path), the server alone
         decides: JP → ``JP-X``, GL/EN → ``GL-X``. This is the case
         that fixes the B1 regression for ``nitter.net/<other>`` rows
         from a non-JP server.
      5. Otherwise — return ``None`` and let the caller fail closed.

    Args:
        url:    The row's ``source_url`` / ``post_url`` value.
        server: The row's ``server`` value (JP / GL / TW / EN / ...).

    Returns:
        The closed-vocabulary short label, or ``None`` when the URL
        + server combination is not in scope.
    """
    if not url:
        return None

    url_lower = url.lower()
    server_norm = (server or "").strip().upper()

    # 1. Known X account handle in URL.
    for srv, handles in _OFFICIAL_X_HANDLES.items():
        for handle in handles:
            if handle in url_lower:
                return "JP-X" if srv == "JP" else "GL-X"

    # 2. Wikiru / Fandom / Bahamut (server-agnostic URL fragments).
    if "reverse1999.wikiru.jp" in url_lower:
        return "JP-Wikiru"
    if "reverse1999.fandom.com" in url_lower:
        return "GL-Fandom"
    if "forum.gamer.com.tw" in url_lower:
        return "Bahamut"

    # 3. Facebook TW (URL fragment + server guard).
    if "facebook.com/reverse1999" in url_lower and server_norm == "TW":
        return "TW-Facebook"

    # 4. Generic X / Nitter — server decides the label.
    on_x_domain = (
        "nitter." in url_lower
        or "x.com/" in url_lower
        or "twitter.com/" in url_lower
    )
    if on_x_domain:
        if server_norm in ("GL", "EN"):
            return "GL-X"
        if server_norm == "JP":
            return "JP-X"

    return None


def short_label_for(
    platform: str,
    account: str,
    url: str = "",
    server: str = "",
) -> Optional[str]:
    """
    Resolve the short ``Sources:`` label for a raw_posts row.

    Args:
        platform: ``raw_posts.platform`` value (e.g. ``"wikiru_jp"``).
        account:  ``raw_posts.account`` value (e.g. ``"Wikiru_JP"``).
        url:      ``raw_posts.url`` value, used as a defense-in-depth
                  fallback when the (platform, account) pair is unknown.
        server:   ``extracted_codes.server`` value (e.g. ``"JP"`` /
                  ``"GL"`` / ``"TW"``). Only consulted for DB-like rows
                  that have no platform / account — the Step 7 main
                  path from ``db.get_unpublished_codes()`` is exactly
                  such a case.

    Returns:
        The closed-vocabulary short label, or ``None`` when the source
        cannot be mapped. The caller is expected to fail closed when
        ``None`` is returned: drop the label rather than fabricate one
        from the URL domain.
    """
    plat_norm = (platform or "").strip().lower()
    acct_norm = (account or "").strip().upper()

    # Primary lookup: (platform, account) pair.
    if plat_norm and acct_norm:
        label = _LOOKUP_BY_PLATFORM_ACCOUNT.get((plat_norm, acct_norm))
        if label is not None:
            return label

    # Secondary lookup: account alone. Some collectors normalize the
    # account field inconsistently (e.g. lowercase vs uppercase).
    for (p, a), label in _LOOKUP_BY_PLATFORM_ACCOUNT.items():
        if plat_norm == p and acct_norm == a.upper():
            return label

    # DB-like fallback: row has no (platform, account) — Step 7 main
    # path from ``db.get_unpublished_codes()``. Combine URL + server
    # to recover the label. This is the B1 fix path.
    if url and (not plat_norm or not acct_norm):
        db_like_label = _resolve_label_from_db_like(url, server)
        if db_like_label is not None:
            return db_like_label

    # Defense-in-depth fallback: URL fragment scan. The matchers here
    # are intentionally narrow so the fallback cannot accidentally
    # produce a label for an unrelated source.
    if url:
        for pattern, label in _LOOKUP_BY_URL_FRAGMENT:
            if pattern.search(url):
                return label

    return None


def deduplicate_labels(labels: list[str]) -> list[str]:
    """
    Deduplicate a list of short labels while preserving first-seen order.

    Per ``docs/research_v1_improvements.md`` §主題 1 §4:

      > 短 source labels 應去重並保序：同一貼文中多個 TW Facebook code 只
      > 顯示一次 ``TW-Facebook``；同時有 JP X 與 Bahamut 時顯示
      > ``Sources: JP-X, Bahamut``。

    Unknown labels (not in ``ALLOWED_SHORT_LABELS``) are passed through
    verbatim so the formatter can still surface them in audit / debug
    paths; only known labels are deduped against each other.
    """
    seen: set[str] = set()
    out: list[str] = []
    for raw in labels:
        lbl = (raw or "").strip()
        if not lbl:
            continue
        if lbl in seen:
            continue
        seen.add(lbl)
        out.append(lbl)
    return out


def render_sources_footer(labels: list[str]) -> str:
    """
    Build the ``Sources: <comma-separated labels>`` line.

    Returns an empty string when the input contains no usable labels —
    callers should treat the empty string as "omit the line entirely"
    rather than emitting a bare ``Sources:`` with no content.

    Deduplication goes through ``deduplicate_labels`` so the contract
    is "first-seen wins, unknown labels are preserved verbatim".
    """
    deduped = deduplicate_labels(list(labels or []))
    if not deduped:
        return ""
    return f"Sources: {', '.join(deduped)}"


__all__ = [
    "ALLOWED_SHORT_LABELS",
    "short_label_for",
    "deduplicate_labels",
    "render_sources_footer",
]
