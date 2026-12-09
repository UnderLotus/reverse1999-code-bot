"""
Source-specific checkpoint serialization.

Active sources:
  - ``facebook`` (TW FetchRSS guid cursor)
  - ``bahamut``  (TW / JP / GL transport-aware content-hash cursor)
  - ``wikiru``   (JP semantic content-hash cursor)
  - ``reddit``   (GL Atom RSS seen_entry_ids cursor)
"""

import json

import config
from storage import db


def _decode_cursor_dict(raw: str | None) -> dict:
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
    return {
        "_transport_checkpoint_corrupted": True,
        "_transport_checkpoint_reason": reason,
        "_transport_checkpoint_error": error,
    }


def _load_transport_checkpoint(source: str, account: str, server: str) -> dict | None:
    cp = db.get_checkpoint(source, account, server)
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
        legacy = dict(decoded)
    else:
        legacy = {}
    if cp.get("cursor_value") and not legacy.get("last_seen_text_sha256"):
        legacy["last_seen_text_sha256"] = cp["cursor_value"]
    if cp.get("last_seen_text_snippet") and not legacy.get("last_seen_text_snippet"):
        legacy["last_seen_text_snippet"] = cp["last_seen_text_snippet"]
    return legacy


def transport_checkpoint_slot(checkpoint: dict | None, transport: str) -> dict | None:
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
    update.update(slot)
    return update


# ── Facebook (TW) ────────────────────────────────────────────────────────────


def load_facebook() -> dict | None:
    cp = db.get_checkpoint("facebook", config.FACEBOOK_ACCOUNT_LABEL, "TW")
    if not cp:
        return None
    return {
        "last_seen_guid": cp.get("cursor_value") or "",
        "last_seen_created_at": cp.get("last_seen_created_at") or "",
        "last_seen_text_snippet": cp.get("last_seen_text_snippet") or "",
        "last_seen_url": cp.get("last_seen_url") or None,
    }


def save_facebook(update: dict) -> None:
    db.upsert_checkpoint(
        source="facebook",
        account=config.FACEBOOK_ACCOUNT_LABEL,
        server="TW",
        cursor_type="guid",
        cursor_value=update.get("last_seen_guid", ""),
        last_seen_created_at=update.get("last_seen_created_at", ""),
        last_seen_text_snippet=update.get("last_seen_text_snippet", ""),
    )


# ── Bahamut (TW / JP / GL) ───────────────────────────────────────────────────


def load_bahamut() -> dict | None:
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
    if update.get("schema_version") != TRANSPORT_CHECKPOINT_SCHEMA_VERSION:
        cursor_value = update.get("last_seen_code_payload_sha256") or update.get("last_seen_text_sha256", "")
        db.upsert_checkpoint(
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
    db.upsert_checkpoint(
        source="bahamut", account="TW", server="TW",
        cursor_type="content_hash", cursor_value=cursor_value,
        cursor_json=json.dumps(update, ensure_ascii=False),
        last_seen_created_at=slot.get("last_seen_created_at"),
        last_seen_text_snippet=slot.get("last_seen_text_snippet"),
    )


# ── Wikiru (JP) ──────────────────────────────────────────────────────────────


def _load_content_hash_checkpoint(source: str, account: str, server: str) -> dict | None:
    cp = db.get_checkpoint(source, account, server)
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
    return {k: v for k, v in out.items() if v}


def _save_content_hash_checkpoint(
    source: str, account: str, server: str, update: dict | None,
) -> None:
    if not update:
        return
    cursor_value = update.get("last_seen_code_payload_sha256", "") or update.get("last_seen_text_sha256", "")
    cursor_json = json.dumps(update, ensure_ascii=False)
    db.upsert_checkpoint(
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
    return _load_content_hash_checkpoint("wikiru", "Wikiru_JP", "JP")


def save_wikiru(update: dict | None) -> None:
    _save_content_hash_checkpoint("wikiru", "Wikiru_JP", "JP", update)


# ── Reddit (GL) ──────────────────────────────────────────────────────────────


def load_reddit() -> dict | None:
    cp = db.get_checkpoint("reddit", "Reddit_GL", "GL")
    if not cp:
        return None
    decoded = _decode_cursor_dict(cp.get("cursor_json"))
    seen_ids = decoded.get("seen_entry_ids")
    if not isinstance(seen_ids, list):
        seen_ids = []
    last_id = decoded.get("last_seen_entry_id") or cp.get("cursor_value") or ""
    if last_id and last_id not in seen_ids:
        seen_ids = [*seen_ids, last_id]
    return {
        "seen_entry_ids": [str(x) for x in seen_ids if x],
        "last_seen_entry_id": str(last_id),
        "last_seen_created_at": cp.get("last_seen_created_at") or decoded.get("last_seen_created_at") or "",
        "last_seen_text_snippet": cp.get("last_seen_text_snippet") or decoded.get("last_seen_text_snippet") or "",
    }


def save_reddit(update: dict | None) -> None:
    if not update:
        return
    last_id = str(update.get("last_seen_entry_id") or "")
    db.upsert_checkpoint(
        source="reddit",
        account="Reddit_GL",
        server="GL",
        cursor_type="reddit_entry_ids",
        cursor_value=last_id,
        cursor_json=json.dumps(update, ensure_ascii=False),
        last_seen_post_id=last_id or None,
        last_seen_created_at=update.get("last_seen_created_at"),
        last_seen_text_snippet=update.get("last_seen_text_snippet"),
    )
