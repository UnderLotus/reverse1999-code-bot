"""
Source-specific checkpoint serialization.

Move-first refactor (ticket "Move checkpoint serialization out of
CodeBot"): ``CodeBot`` used to own both orchestration and the SQLite
encoding / decoding of every source's checkpoint. This module owns the
storage-side half:

    DB checkpoint row  <->  source-specific checkpoint dict

while ``main.py`` keeps the orchestration half (when to load, which
collector succeeded, when to advance) and ``main_policy.py`` keeps the
advance-policy half (``decide_checkpoint_actions``).

Each source's semantics stay explicit — there is deliberately no
generic checkpoint adapter / registry.  Shared JSON decode plumbing is
the only local deduplication.
"""

import json
import sys
from typing import Optional

import config


def _db():
    """Resolve the storage.db module lazily.

    Mirrors ``pipeline.extraction_persistence._db``: tests pin
    ``sys.modules["storage.db"]`` at runtime, and an eager
    ``from storage import db`` would keep the import-time object and
    silently miss those pins.

    If the package has not been imported yet (module used standalone),
    fall back to a real import so the module works independently of
    call-site import order.
    """
    import importlib

    package = sys.modules.get("storage")
    if package is None:
        return importlib.import_module("storage.db")
    db = getattr(package, "db", None)
    if db is not None:
        return db
    pinned = sys.modules.get("storage.db")
    if pinned is not None:
        return pinned
    return importlib.import_module("storage.db")


def _decode_cursor_dict(raw: Optional[str]) -> dict:
    """Decode a ``cursor_json`` string into a dict.

    Malformed / non-dict payloads decode to ``{}`` (the legacy-shaped
    migration branch), matching the permissive load helpers that must
    distinguish "no JSON envelope" from "JSON envelope present but
    invalid" at the call site.
    """
    if not raw:
        return {}
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


# ── Twitter / Nitter ─────────────────────────────────────────────────────


def load_twitter() -> dict | None:
    """Load Twitter/Nitter checkpoints keyed by server (GL/JP)."""
    result = {}
    for server in ("GL", "JP"):
        cp = _db().get_checkpoint("nitter", f"@Reverse1999_{server}", server)
        if cp:
            result[server] = {
                "last_seen_tweet_id": cp.get("cursor_value") or cp.get("last_seen_post_id") or "",
                "last_seen_created_at": cp.get("last_seen_created_at") or "",
                "last_seen_text_snippet": cp.get("last_seen_text_snippet") or "",
            }
    return result if result else None


def save_twitter(update: dict) -> None:
    """Save Twitter/Nitter checkpoint updates for each server."""
    for server, data in update.items():
        account = f"@Reverse1999_{server}"
        _db().upsert_checkpoint(
            source="nitter",
            account=account,
            server=server,
            cursor_type="tweet_id",
            cursor_value=data.get("last_seen_tweet_id", ""),
            last_seen_post_id=data.get("last_seen_tweet_id"),
            last_seen_created_at=data.get("last_seen_created_at"),
            last_seen_text_snippet=data.get("last_seen_text_snippet"),
        )


# ── Facebook ─────────────────────────────────────────────────────────────


def load_facebook() -> dict | None:
    """Load Facebook checkpoint from SQLite. Returns dict or None."""
    cp = _db().get_checkpoint("facebook", config.FACEBOOK_ACCOUNT_LABEL, "TW")
    if not cp:
        return None
    return {
        "last_seen_guid": cp.get("cursor_value") or "",
        "last_seen_created_at": cp.get("last_seen_created_at") or "",
        "last_seen_text_snippet": cp.get("last_seen_text_snippet") or "",
        "last_seen_url": cp.get("last_seen_url") or None,
    }


def save_facebook(update: dict) -> None:
    """Save Facebook guid-based checkpoint."""
    _db().upsert_checkpoint(
        source="facebook",
        account=config.FACEBOOK_ACCOUNT_LABEL,
        server="TW",
        cursor_type="guid",
        cursor_value=update.get("last_seen_guid", ""),
        last_seen_created_at=update.get("last_seen_created_at", ""),
        last_seen_text_snippet=update.get("last_seen_text_snippet", ""),
    )


# ── Bahamut ──────────────────────────────────────────────────────────────


def load_bahamut() -> dict | None:
    """Load Bahamut checkpoint from SQLite. Returns dict keyed by server or None.

    Round-3 fix: distinguish a present-but-invalid ``cursor_json`` from
    an absent one. Truncated JSON, non-dict top-level, and other
    malformed shapes are NOT silently reinterpreted as a legacy
    checkpoint (that path let a corrupted row erase the strict-decoded
    baseline identity, then the next cycle re-emitted the snapshot
    as ``new``). When ``cursor_json`` is present-but-invalid we
    surface a corruption marker on the returned dict and leave the
    stored bytes unchanged; ``_collect_bahamut`` flips
    ``_bahamut_ok`` to False so the cycle fails closed without
    advancing the checkpoint or growing the downstream tables.

    The legacy ``cursor_value`` alias still maps to
    ``last_seen_text_sha256`` for genuinely-old checkpoints whose
    ``cursor_json`` is empty (the one-time validated semantic
    migration path).
    """
    cp = _db().get_checkpoint("bahamut", "TW", "TW")
    if not cp:
        return None
    cursor_json = cp.get("cursor_json")

    # Round-3: present-but-invalid cursor_json is a source failure.
    # A truly-absent cursor_json (``None`` / ``""``) is the legacy
    # fresh-DB migration branch and stays untouched.
    if cursor_json:
        try:
            decoded = json.loads(cursor_json)
        except (TypeError, ValueError) as exc:
            return {
                "_bahamut_cursor_corrupted": True,
                "_bahamut_cursor_reason": (
                    "cursor_json_truncated_or_invalid_json"
                ),
                "_bahamut_cursor_error": str(exc),
            }
        if not isinstance(decoded, dict):
            return {
                "_bahamut_cursor_corrupted": True,
                "_bahamut_cursor_reason": (
                    "cursor_json_top_level_not_dict:"
                    f"{type(decoded).__name__}"
                ),
            }
        cursor: dict = decoded
    else:
        cursor = {}
    # Preserve legacy rows without rewriting them. Older checkpoints may
    # hold only cursor_value/raw hash and no JSON semantic field; exposing
    # that value as last_seen_text_sha256 lets the collector perform the
    # one-time validated semantic-baseline migration.
    if not cursor.get("last_seen_text_sha256") and cp.get("cursor_value"):
        cursor["last_seen_text_sha256"] = cp["cursor_value"]
    for source_key, target_key in (
        ("last_seen_created_at", "last_seen_created_at"),
        ("last_seen_text_snippet", "last_seen_text_snippet"),
    ):
        if not cursor.get(target_key) and cp.get(source_key):
            cursor[target_key] = cp[source_key]
    return cursor or None


def has_bahamut_semantic_checkpoint() -> bool:
    """Return True iff a Bahamut checkpoint row exists that already
    carries a semantic (provider-independent) hash.

    ``load_bahamut`` is permissive: it surfaces the legacy
    raw-hash value via the ``last_seen_text_sha256`` alias so the
    collector can perform the one-time semantic migration. That alias
    would otherwise confuse cold-start suppression, which must only
    fire on truly fresh DBs. A checkpoint row whose ``cursor_json``
    already carries ``last_seen_code_payload_sha256`` is the
    post-migration shape; a row whose ``cursor_value`` is set but
    whose JSON envelope is empty is the legacy shape we must
    migrate through the formal collector path.
    """
    cp = _db().get_checkpoint("bahamut", "TW", "TW")
    if not cp:
        return False
    cursor_json = cp.get("cursor_json")
    if not cursor_json:
        return False
    try:
        decoded = json.loads(cursor_json)
    except (TypeError, ValueError):
        return False
    return bool(
        isinstance(decoded, dict)
        and decoded.get("last_seen_code_payload_sha256")
    )


def save_bahamut(update: dict) -> None:
    """Save Bahamut first-floor content-hash checkpoint."""
    cursor_json = json.dumps(update, ensure_ascii=False)
    cursor_value = update.get("last_seen_code_payload_sha256") or update.get("last_seen_text_sha256", "")
    _db().upsert_checkpoint(
        source="bahamut",
        account="TW",
        server="TW",
        cursor_type="content_hash",
        cursor_value=cursor_value,
        cursor_json=cursor_json,
        last_seen_created_at=update.get("last_seen_created_at"),
        last_seen_text_snippet=update.get("last_seen_text_snippet"),
    )


# ── Wikiru / Fandom (content-hash wiki / promo-page sources) ─────────────


def _load_content_hash_checkpoint(source: str, account: str, server: str) -> dict | None:
    """Shared load for the Wikiru / Fandom content-hash checkpoints.

    Returns the canonical payload sha (emit gate), the raw parent sha
    (observability / migration alias), plus ``last_seen_url`` /
    ``last_seen_text_snippet``, or ``None`` if the row does not exist.
    """
    cp = _db().get_checkpoint(source, account, server)
    if not cp:
        return None
    cursor_json_str = cp.get("cursor_json") or ""
    decoded = _decode_cursor_dict(cursor_json_str)
    code_payload_sha = decoded.get("last_seen_code_payload_sha256") or ""
    text_sha = (
        decoded.get("last_seen_text_sha256")
        or cp.get("cursor_value")
        or ""
    )
    url = (
        decoded.get("last_seen_url")
        or (cursor_json_str if not decoded else "")
        or ""
    )
    snippet = (
        decoded.get("last_seen_text_snippet")
        or cp.get("last_seen_text_snippet")
        or ""
    )
    out: dict = {
        "last_seen_code_payload_sha256": code_payload_sha,
        "last_seen_text_sha256": text_sha,
        "last_seen_url": url,
        "last_seen_text_snippet": snippet,
    }
    # Strip empty keys so the collector's ``checkpoint.get(...)``
    # returns ``None`` on a legacy checkpoint that did not have
    # the new field — that's how it knows to fall back to the
    # legacy ``last_seen_text_sha256`` match.
    return {k: v for k, v in out.items() if v}


def _save_content_hash_checkpoint(
    source: str, account: str, server: str, update: dict | None,
) -> None:
    """Shared save for the Wikiru / Fandom content-hash checkpoints.

    ``cursor_value`` now carries the canonical parser-row-set sha, not
    the raw-HTML parent sha. The raw parent sha is still embedded in
    ``cursor_json`` as ``last_seen_text_sha256``.
    """
    if not update:
        return
    cursor_value = update.get("last_seen_code_payload_sha256", "")
    if not cursor_value:
        # Defensive: a caller that somehow hands us an update
        # without the new key falls back to the legacy raw-sha
        # so we don't accidentally write an empty cursor_value.
        cursor_value = update.get("last_seen_text_sha256", "")
    cursor_json = json.dumps(update, ensure_ascii=False)
    _db().upsert_checkpoint(
        source=source,
        account=account,
        server=server,
        cursor_type="content_hash",
        cursor_value=cursor_value,
        cursor_json=cursor_json,
        last_seen_created_at=update.get("last_seen_created_at"),
        last_seen_text_snippet=update.get("last_seen_text_snippet"),
    )


def load_wikiru() -> dict | None:
    """Load Wikiru JP content-hash checkpoint (see
    :func:`_load_content_hash_checkpoint`)."""
    return _load_content_hash_checkpoint("wikiru", "Wikiru_JP", "JP")


def save_wikiru(update: dict | None) -> None:
    """Save Wikiru JP content-hash checkpoint."""
    _save_content_hash_checkpoint("wikiru", "Wikiru_JP", "JP", update)


def load_fandom() -> dict | None:
    """Load Fandom GL content-hash checkpoint (see
    :func:`_load_content_hash_checkpoint`)."""
    return _load_content_hash_checkpoint("fandom", "Fandom_GL", "GL")


def save_fandom(update: dict | None) -> None:
    """Save Fandom GL content-hash checkpoint."""
    _save_content_hash_checkpoint("fandom", "Fandom_GL", "GL", update)


# ── Pocket Tactics ───────────────────────────────────────────────────────


def load_pockettactics() -> dict | None:
    """Load Pocket Tactics GL checkpoint.

    Pocket Tactics uses the same ``content_hash`` cursor type as
    Wikiru / Fandom; the freshness evidence is stored as
    ``last_seen_article_modified_time`` inside ``cursor_json`` and
    is consumed by ``PocketTacticsCollector._checkpoint_freshness``.
    """
    cp = _db().get_checkpoint("pockettactics", "PocketTactics", "GL")
    if cp is None:
        return None
    inner = _decode_cursor_dict(cp.get("cursor_json") or "")
    # Flatten the cursor_json into the public checkpoint shape so
    # callers don't need to know about the storage layer's
    # nested format.
    out = dict(inner)
    if "last_seen_text_sha256" not in out and cp.get("cursor_value"):
        out["last_seen_text_sha256"] = cp["cursor_value"]
    return out


def save_pockettactics(update: dict | None) -> None:
    """Save Pocket Tactics GL content-hash + freshness checkpoint.

    ``cursor_value`` is the page body sha (acts as the same
    ``content_hash`` cursor type that Wikiru / Fandom use so the
    storage layer's index layout stays symmetric). The full
    update payload (including the freshness evidence
    ``last_seen_article_modified_time``) is preserved in
    ``cursor_json`` so ``load_pockettactics`` can recover it on the
    next cycle.
    """
    if not update:
        return
    cursor_value = update.get("last_seen_text_sha256", "")
    cursor_json = json.dumps(update, ensure_ascii=False)
    # t_a212d9d6: the checkpoint row must carry the synthetic post
    # id (``f"pt_{body_sha[:16]}"`` from the collector). The
    # collector payload does not echo the post id (the id is
    # derived from the body sha that already lives in
    # ``cursor_value``), so we reconstruct it deterministically
    # here for audit-friendliness.
    synthetic_post_id = ""
    if cursor_value:
        synthetic_post_id = f"pt_{cursor_value[:16]}"
    _db().upsert_checkpoint(
        source="pockettactics",
        account="PocketTactics",
        server="GL",
        cursor_type="content_hash",
        cursor_value=cursor_value,
        cursor_json=cursor_json,
        last_seen_post_id=synthetic_post_id or None,
        last_seen_created_at=update.get("last_seen_article_modified_time"),
        last_seen_text_snippet=update.get("last_seen_text_snippet"),
    )
