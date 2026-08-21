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
    """Decode a legacy cursor JSON payload permissively.

    Wikiru retains its historical compatibility behavior. The three
    transport-aware sources use ``_load_transport_checkpoint`` below, which
    rejects malformed non-empty JSON instead of silently treating it as new.
    """
    if not raw:
        return {}
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


TRANSPORT_CHECKPOINT_SCHEMA_VERSION = 2
_TRANSPORTS = ("jina", "direct")


def _corrupted_transport_checkpoint(reason: str, error: str = "") -> dict:
    """Return a non-throwing corruption marker for collector wrappers."""
    return {
        "_transport_checkpoint_corrupted": True,
        "_transport_checkpoint_reason": reason,
        "_transport_checkpoint_error": error,
    }


def _load_transport_checkpoint(source: str, account: str, server: str) -> dict | None:
    """Load a transport-aware checkpoint without rewriting legacy bytes."""
    cp = _db().get_checkpoint(source, account, server)
    if not cp:
        return None
    raw = cp.get("cursor_json") or ""
    if raw:
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError) as exc:
            return _corrupted_transport_checkpoint("invalid_json", str(exc))
        if not isinstance(decoded, dict):
            return _corrupted_transport_checkpoint(
                "top_level_not_dict:" + type(decoded).__name__
            )
        if "schema_version" in decoded:
            if decoded.get("schema_version") != TRANSPORT_CHECKPOINT_SCHEMA_VERSION:
                return _corrupted_transport_checkpoint(
                    "unsupported_schema_version:" + str(decoded.get("schema_version"))
                )
            slots = decoded.get("transport_slots")
            completed = decoded.get("last_completed_transport")
            if (
                not isinstance(slots, dict)
                or not slots
                or completed not in _TRANSPORTS
                or completed not in slots
                or any(
                    key not in _TRANSPORTS
                    or not isinstance(value, dict)
                    or not isinstance(value.get("last_seen_text_sha256"), str)
                    or not value.get("last_seen_text_sha256")
                    for key, value in slots.items()
                )
            ):
                return _corrupted_transport_checkpoint("invalid_transport_slots")
            return decoded
        # Existing non-v2 JSON is an unscoped legacy candidate. Never infer
        # which transport produced it; the first observed transport decides.
        legacy = dict(decoded)
    else:
        legacy = {}
    if cp.get("cursor_value") and not legacy.get("last_seen_text_sha256"):
        legacy["last_seen_text_sha256"] = cp["cursor_value"]
    if cp.get("last_seen_text_snippet") and not legacy.get("last_seen_text_snippet"):
        legacy["last_seen_text_snippet"] = cp["last_seen_text_snippet"]
    return legacy


def transport_checkpoint_slot(checkpoint: dict | None, transport: str) -> dict | None:
    """Return one transport slot, or the unscoped legacy candidate."""
    if not checkpoint or checkpoint.get("_transport_checkpoint_corrupted"):
        return None
    if checkpoint.get("schema_version") == TRANSPORT_CHECKPOINT_SCHEMA_VERSION:
        slot = checkpoint.get("transport_slots", {}).get(transport)
        return slot if isinstance(slot, dict) else None
    legacy = checkpoint.get("_legacy_unscoped")
    return legacy if isinstance(legacy, dict) else checkpoint


def is_transport_checkpoint_v2(checkpoint: dict | None) -> bool:
    return bool(
        checkpoint
        and checkpoint.get("schema_version") == TRANSPORT_CHECKPOINT_SCHEMA_VERSION
        and isinstance(checkpoint.get("transport_slots"), dict)
    )


def latest_transport_value(checkpoint: dict | None, key: str):
    """Return a value from the last completed slot, then the other slot."""
    if not checkpoint:
        return None
    if is_transport_checkpoint_v2(checkpoint):
        completed = checkpoint.get("last_completed_transport")
        ordered = [completed, *[name for name in _TRANSPORTS if name != completed]]
        for name in ordered:
            slot = checkpoint["transport_slots"].get(name)
            if isinstance(slot, dict) and slot.get(key):
                return slot[key]
        return None
    legacy = transport_checkpoint_slot(checkpoint, "direct") or {}
    return legacy.get(key) if isinstance(legacy, dict) else None


def merge_persisted_transport_checkpoint(
    source: str,
    account: str,
    server: str,
    update: dict,
) -> dict:
    """Merge an update with the current row before writing it."""
    current = _load_transport_checkpoint(source, account, server)
    if current and current.get("_transport_checkpoint_corrupted"):
        raise ValueError(
            f"refusing to overwrite corrupted {source} transport checkpoint"
        )
    if (
        is_transport_checkpoint_v2(current)
        and is_transport_checkpoint_v2(update)
    ):
        merged = dict(update)
        slots = {
            name: dict(value)
            for name, value in current["transport_slots"].items()
            if isinstance(value, dict) and name in _TRANSPORTS
        }
        slots.update({
            name: dict(value)
            for name, value in update["transport_slots"].items()
            if isinstance(value, dict) and name in _TRANSPORTS
        })
        merged["transport_slots"] = slots
        return merged
    return update


def build_transport_checkpoint_update(
    checkpoint: dict | None,
    transport: str,
    slot: dict,
) -> dict:
    """Merge one completed transport slot into a schema-v2 update."""
    if transport not in _TRANSPORTS:
        raise ValueError(f"unsupported checkpoint transport: {transport}")
    slots: dict[str, dict] = {}
    if is_transport_checkpoint_v2(checkpoint):
        for name, value in checkpoint.get("transport_slots", {}).items():
            if isinstance(value, dict) and name in _TRANSPORTS:
                slots[name] = dict(value)
    slots[transport] = dict(slot)
    update = {
        "schema_version": TRANSPORT_CHECKPOINT_SCHEMA_VERSION,
        "last_completed_transport": transport,
        "transport_slots": slots,
    }
    # Keep a bounded flat compatibility view for existing logs/tests/tools;
    # collectors and v2 storage comparisons use transport_slots as authority.
    update.update(slot)
    return update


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
    """Load Bahamut transport-specific checkpoint without rewriting bytes."""
    loaded = _load_transport_checkpoint("bahamut", "TW", "TW")
    if loaded and loaded.get("_transport_checkpoint_corrupted"):
        return {
            "_bahamut_cursor_corrupted": True,
            "_bahamut_cursor_reason": (
                "cursor_json_truncated_or_invalid_json"
                if loaded.get("_transport_checkpoint_reason") == "invalid_json"
                else "cursor_json_" + str(loaded.get("_transport_checkpoint_reason"))
            ),
            "_bahamut_cursor_error": loaded.get("_transport_checkpoint_error", ""),
            "_transport_checkpoint_corrupted": True,
        }
    return loaded


def save_bahamut(update: dict) -> None:
    """Save Bahamut v2 checkpoint and preserve both transport slots."""
    if update.get("schema_version") != TRANSPORT_CHECKPOINT_SCHEMA_VERSION:
        cursor_value = update.get("last_seen_code_payload_sha256") or update.get("last_seen_text_sha256", "")
        _db().upsert_checkpoint(
            source="bahamut", account="TW", server="TW",
            cursor_type="content_hash", cursor_value=cursor_value,
            cursor_json=json.dumps(update, ensure_ascii=False),
            last_seen_created_at=update.get("last_seen_created_at"),
            last_seen_text_snippet=update.get("last_seen_text_snippet"),
        )
        return
    update = merge_persisted_transport_checkpoint("bahamut", "TW", "TW", update)
    transport = update.get("last_completed_transport", "direct")
    slot = transport_checkpoint_slot(update, transport) or update
    cursor_value = slot.get("last_seen_text_sha256", "")
    _db().upsert_checkpoint(
        source="bahamut", account="TW", server="TW",
        cursor_type="content_hash", cursor_value=cursor_value,
        cursor_json=json.dumps(update, ensure_ascii=False),
        last_seen_created_at=slot.get("last_seen_created_at"),
        last_seen_text_snippet=slot.get("last_seen_text_snippet"),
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
    """Load Fandom GL transport-specific content checkpoint."""
    return _load_transport_checkpoint("fandom", "Fandom_GL", "GL")


def save_fandom(update: dict | None) -> None:
    """Save Fandom GL transport-specific checkpoint."""
    if not update:
        return
    if update.get("schema_version") != TRANSPORT_CHECKPOINT_SCHEMA_VERSION:
        _save_content_hash_checkpoint("fandom", "Fandom_GL", "GL", update)
        return
    update = merge_persisted_transport_checkpoint("fandom", "Fandom_GL", "GL", update)
    transport = update.get("last_completed_transport", "direct")
    slot = transport_checkpoint_slot(update, transport) or update
    cursor_value = slot.get("last_seen_text_sha256", "")
    _db().upsert_checkpoint(
        source="fandom", account="Fandom_GL", server="GL",
        cursor_type="content_hash", cursor_value=cursor_value,
        cursor_json=json.dumps(update, ensure_ascii=False),
        last_seen_text_snippet=slot.get("last_seen_text_snippet"),
    )


# ── Pocket Tactics ───────────────────────────────────────────────────────


def load_pockettactics() -> dict | None:
    """Load Pocket Tactics GL transport-specific checkpoint."""
    return _load_transport_checkpoint("pockettactics", "PocketTactics", "GL")


def save_pockettactics(update: dict | None) -> None:
    """Save Pocket Tactics v2 checkpoint and preserve both slots."""
    if not update:
        return
    if update.get("schema_version") != TRANSPORT_CHECKPOINT_SCHEMA_VERSION:
        cursor_value = update.get("last_seen_text_sha256", "")
        synthetic_post_id = f"pt_{cursor_value[:16]}" if cursor_value else ""
        _db().upsert_checkpoint(
            source="pockettactics", account="PocketTactics", server="GL",
            cursor_type="content_hash", cursor_value=cursor_value,
            cursor_json=json.dumps(update, ensure_ascii=False),
            last_seen_post_id=synthetic_post_id or None,
            last_seen_created_at=update.get("last_seen_article_modified_time"),
            last_seen_text_snippet=update.get("last_seen_text_snippet"),
        )
        return
    update = merge_persisted_transport_checkpoint("pockettactics", "PocketTactics", "GL", update)
    transport = update.get("last_completed_transport", "direct")
    slot = transport_checkpoint_slot(update, transport) or update
    cursor_value = slot.get("last_seen_text_sha256", "")
    synthetic_post_id = f"pt_{cursor_value[:16]}" if cursor_value else None
    _db().upsert_checkpoint(
        source="pockettactics", account="PocketTactics", server="GL",
        cursor_type="content_hash", cursor_value=cursor_value,
        cursor_json=json.dumps(update, ensure_ascii=False),
        last_seen_post_id=synthetic_post_id,
        last_seen_created_at=slot.get("last_seen_article_modified_time"),
        last_seen_text_snippet=slot.get("last_seen_text_snippet"),
    )
