"""
R1999 Code Bot v2 — Reddit GL collector (Arctic Shift JSON API + optional Atom RSS).

Monitors public Reverse: 1999 Reddit submissions (default:
``https://arctic-shift.photon-reddit.com/api/posts/search?subreddit=Reverse1999Codes&limit=15&sort=desc``),
extracts titles, flairs, and readable body text, and tracks a bounded set of
seen entry IDs in the checkpoint so reordered or edited posts neither duplicate
nor slip through.

Also supports Atom XML feeds if an operator points ``REDDIT_FEED_URLS`` at a
custom Atom/RSS bridge; non-Atom HTML/XML and malformed JSON fail closed.

All redemption-code recognition and active/expired decisions belong to
``LLMFineFilter``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime

import requests

import config
from collectors.jina_reader import html_to_readable_text
from collectors.retry import fetch_with_retry

logger = logging.getLogger(__name__)

REDDIT_ACCOUNT = "Reddit_GL"
_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}
_MAX_SEEN_IDS = 120
_WS_COLLAPSE_RE = re.compile(r"[ \t]+")
_DELETED_MARKERS = frozenset({"[removed]", "[deleted]"})


def _parse_iso_datetime(raw: str) -> datetime | None:
    """Parse an Atom ISO-8601 timestamp into a UTC datetime, or None."""
    if not raw:
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _entry_identity(entry_id: str, link: str, title: str, updated: str) -> tuple[str, str]:
    """Derive stable canonical key and post_id from a Reddit submission.

    Returns ``(raw_entry_key, post_id)``.
    """
    raw_key = (entry_id or link or f"{title}|{updated}").strip()
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:16]
    return raw_key, f"rd_{digest}"


def _clean_html_body(raw_html: str) -> str:
    """Convert Reddit Atom HTML content into clean readable text."""
    if not raw_html:
        return ""
    text = html_to_readable_text(raw_html)
    # Strip boilerplate "submitted by /u/... [link] [comments]" footer lines.
    lines: list[str] = []
    for line in text.splitlines():
        cleaned = _WS_COLLAPSE_RE.sub(" ", line).strip()
        if not cleaned:
            continue
        if cleaned in {"[link]", "[comments]", "submitted by"}:
            continue
        lines.append(cleaned)
    return "\n".join(lines).strip()


def parse_arctic_shift_json(json_text: str, feed_url: str = "") -> list[dict]:
    """Parse an Arctic Shift Reddit submissions JSON payload into oldest-first post dicts.

    Expected shape: ``{"data": [ { "id": ..., "title": ..., "selftext": ...,
    "link_flair_text": ..., "created_utc": ..., "permalink": ... }, ... ]}``.

    Raises ``ValueError`` / ``json.JSONDecodeError`` on invalid JSON or
    unexpected payload structure so callers fail closed.
    """
    payload = json.loads(json_text)
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("Expected Arctic Shift JSON object with 'data' list")

    posts: list[dict] = []
    for item in payload["data"]:
        if not isinstance(item, dict):
            continue
        if item.get("removed_by_category"):
            continue

        raw_sub_id = str(item.get("id") or "").strip()
        raw_id = f"t3_{raw_sub_id}" if raw_sub_id else ""
        title = str(item.get("title") or "").strip()
        selftext = str(item.get("selftext") or "").strip()
        if selftext.lower() in _DELETED_MARKERS:
            selftext = ""

        flair = str(item.get("link_flair_text") or "").strip()
        permalink = str(item.get("permalink") or "").strip()
        if permalink.startswith("/"):
            link = f"https://www.reddit.com{permalink}"
        elif permalink.startswith(("http://", "https://")):
            link = permalink
        else:
            link = str(item.get("url") or feed_url).strip()

        parsed_dt: datetime | None = None
        created_utc = item.get("created_utc")
        if isinstance(created_utc, (int, float)) and created_utc > 0:
            parsed_dt = datetime.fromtimestamp(float(created_utc), tz=UTC)
        created_iso = (
            parsed_dt.isoformat() if parsed_dt is not None else datetime.now(UTC).isoformat()
        )

        parts: list[str] = []
        if flair:
            parts.append(f"[Tags: {flair}]")
        if title:
            parts.append(f"Title: {title}")
        if selftext and selftext.lower() != title.lower():
            parts.append(selftext)
        full_text = "\n".join(parts).strip()
        if not full_text:
            continue

        entry_key, post_id = _entry_identity(raw_id, link, title, created_iso)
        raw_payload = json.dumps(
            {
                "id": raw_sub_id,
                "title": title,
                "selftext": selftext,
                "flair": flair,
                "permalink": permalink,
            },
            ensure_ascii=False,
        )
        raw_payload_sha256 = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()
        raw_payload_excerpt = raw_payload[: config.RAW_PAYLOAD_EXCERPT_MAX_CHARS]

        posts.append({
            "id": post_id,
            "_reddit_entry_id": entry_key,
            "_parsed_dt": parsed_dt,
            "text": full_text,
            "created_at": created_iso,
            "has_image": False,
            "is_retweet": False,
            "url": link or feed_url,
            "account": REDDIT_ACCOUNT,
            "server": "GL",
            "platform": "reddit_gl",
            "media_urls": [],
            "raw_payload_sha256": raw_payload_sha256,
            "raw_payload_excerpt": raw_payload_excerpt,
            "raw_source_kind": "reddit_arctic_shift_json",
        })

    posts.sort(key=lambda p: p["_parsed_dt"] or datetime.min.replace(tzinfo=UTC))
    return posts


def parse_reddit_atom_feed(xml_text: str, feed_url: str = "") -> list[dict]:
    """Parse a Reddit Atom XML feed into normalized oldest-first post dicts.

    Raises ``ET.ParseError`` on malformed XML and ``ValueError`` when the
    root element is not an Atom ``<feed>`` (e.g. HTTP 200 HTML block/login
    pages or non-Atom XML) so callers fail closed instead of treating error
    pages as healthy empty feeds.
    """
    root = ET.fromstring(xml_text.encode("utf-8"))
    tag = root.tag or ""
    if tag.startswith("{"):
        ns, local = tag[1:].split("}", 1)
        if local != "feed" or ns != _ATOM_NS["atom"]:
            raise ValueError(f"Expected Atom <feed> root element, got {tag!r}")
    elif tag != "feed":
        raise ValueError(f"Expected Atom <feed> root element, got {tag!r}")

    entries = root.findall("atom:entry", _ATOM_NS)
    if not entries:
        # Handle namespace-free test XML defensively.
        entries = root.findall("entry")

    posts: list[dict] = []
    for entry in entries:
        id_elem = entry.find("atom:id", _ATOM_NS)
        if id_elem is None:
            id_elem = entry.find("id")
        raw_id = (id_elem.text or "").strip() if id_elem is not None else ""

        title_elem = entry.find("atom:title", _ATOM_NS)
        if title_elem is None:
            title_elem = entry.find("title")
        title = (title_elem.text or "").strip() if title_elem is not None else ""

        link = ""
        for link_elem in entry.findall("atom:link", _ATOM_NS) or entry.findall("link"):
            href = (link_elem.attrib.get("href") or "").strip()
            rel = (link_elem.attrib.get("rel") or "alternate").strip().lower()
            if href and rel == "alternate":
                link = href
                break
            if href and not link:
                link = href

        updated_elem = entry.find("atom:updated", _ATOM_NS)
        if updated_elem is None:
            updated_elem = entry.find("updated")
        published_elem = entry.find("atom:published", _ATOM_NS)
        if published_elem is None:
            published_elem = entry.find("published")
        created_raw = ""
        if published_elem is not None and published_elem.text:
            created_raw = published_elem.text.strip()
        elif updated_elem is not None and updated_elem.text:
            created_raw = updated_elem.text.strip()
        updated_raw = (
            updated_elem.text.strip()
            if updated_elem is not None and updated_elem.text
            else created_raw
        )

        # Flair / subreddit category metadata helps the LLM distinguish active
        # vs expired posts (e.g. r/Reverse1999Codes flairs).
        categories: list[str] = []
        for cat in entry.findall("atom:category", _ATOM_NS) or entry.findall("category"):
            label = (cat.attrib.get("label") or cat.attrib.get("term") or "").strip()
            if label and label not in categories:
                categories.append(label)

        content_elem = entry.find("atom:content", _ATOM_NS)
        if content_elem is None:
            content_elem = entry.find("content")
        raw_content = (content_elem.text or "") if content_elem is not None else ""
        body_text = _clean_html_body(raw_content)

        parts: list[str] = []
        if categories:
            parts.append(f"[Tags: {', '.join(categories)}]")
        if title:
            parts.append(f"Title: {title}")
        if body_text:
            parts.append(body_text)
        full_text = "\n".join(parts).strip()
        if not full_text:
            continue

        entry_key, post_id = _entry_identity(raw_id, link, title, updated_raw)
        parsed_dt = _parse_iso_datetime(created_raw) or _parse_iso_datetime(updated_raw)

        raw_payload = raw_content or title
        raw_payload_sha256 = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()
        raw_payload_excerpt = raw_payload[: config.RAW_PAYLOAD_EXCERPT_MAX_CHARS]

        posts.append({
            "id": post_id,
            "_reddit_entry_id": entry_key,
            "_parsed_dt": parsed_dt,
            "text": full_text,
            "created_at": created_raw or updated_raw or datetime.now(UTC).isoformat(),
            "has_image": False,
            "is_retweet": False,
            "url": link or feed_url,
            "account": REDDIT_ACCOUNT,
            "server": "GL",
            "platform": "reddit_gl",
            "media_urls": [],
            "raw_payload_sha256": raw_payload_sha256,
            "raw_payload_excerpt": raw_payload_excerpt,
            "raw_source_kind": "reddit_atom_rss",
        })

    # Oldest -> newest for deterministic incremental ordering.
    posts.sort(key=lambda p: p["_parsed_dt"] or datetime.min.replace(tzinfo=UTC))
    return posts


def parse_reddit_feed(payload_text: str, feed_url: str = "") -> list[dict]:
    """Dispatch Reddit feed parsing for Arctic Shift JSON or Atom XML payloads.

    Fails closed (raises ``ValueError`` / ``ET.ParseError`` / ``json.JSONDecodeError``)
    on HTML error pages, non-Atom XML, or non-Arctic-Shift JSON objects.
    """
    stripped = (payload_text or "").lstrip()
    if stripped.startswith("{"):
        return parse_arctic_shift_json(payload_text, feed_url=feed_url)
    if stripped.startswith("<"):
        return parse_reddit_atom_feed(payload_text, feed_url=feed_url)
    raise ValueError("Unsupported Reddit feed payload (expected JSON object or Atom XML)")


def _open_session(feed_url: str = "") -> requests.Session:
    session = requests.Session()
    lower_url = (feed_url or "").lower()
    if lower_url.endswith((".rss", ".xml")) or ".rss?" in lower_url or ".xml?" in lower_url:
        accept = "application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8"
    else:
        accept = "application/json, */*;q=0.8"
    session.headers.update({
        "User-Agent": config.REDDIT_USER_AGENT,
        "Accept": accept,
        "Connection": "close",
    })
    return session


class RedditCollector:
    """Collect GL Reverse: 1999 posts from configured Reddit JSON / Atom endpoints."""

    def __init__(self):
        self._timeout = config.REDDIT_REQUEST_TIMEOUT_SECONDS
        self._cold_start_limit = config.REDDIT_COLD_START_LIMIT
        self._feed_urls = list(config.REDDIT_FEED_URLS)

    def _fetch_feed_xml(self, feed_url: str) -> str:
        """Fetch raw response text (Arctic Shift JSON or Atom XML) with retry."""
        def attempt() -> str:
            session = _open_session(feed_url)
            try:
                resp = session.get(feed_url, timeout=self._timeout)
            finally:
                session.close()
            if resp.status_code != 200:
                raise requests.HTTPError(
                    f"Reddit feed returned status {resp.status_code} for url={feed_url}",
                    response=resp,
                )
            if not resp.text.strip():
                raise ValueError(f"Reddit feed returned empty body for url={feed_url}")
            return resp.text

        return fetch_with_retry(attempt, label="reddit_gl_feed")

    def fetch_recent_posts(
        self, checkpoint: dict | None = None
    ) -> tuple[list[dict], dict | None]:
        """Fetch unseen posts across configured Reddit feeds.

        Checkpoint format:
            * ``seen_entry_ids``: bounded list of previously processed entry IDs
            * ``last_seen_entry_id``: newest seen entry ID
            * ``last_seen_created_at``: ISO timestamp of newest seen entry
            * ``last_seen_text_snippet``: bounded preview of newest seen entry

        Raises on total failure across all configured feeds so the caller
        records ``reddit_source_unavailable`` and preserves the prior checkpoint.
        """
        if not self._feed_urls:
            logger.info("Reddit GL collector: no REDDIT_FEED_URLS configured; skipping")
            return [], None

        all_parsed: list[dict] = []
        seen_in_cycle: set[str] = set()
        errors: list[str] = []

        for feed_url in self._feed_urls:
            try:
                payload_text = self._fetch_feed_xml(feed_url)
                parsed = parse_reddit_feed(payload_text, feed_url=feed_url)
            except (requests.RequestException, ET.ParseError, ValueError) as exc:
                logger.warning("Reddit GL feed failed (%s): %s", feed_url, exc)
                errors.append(f"{feed_url}: {type(exc).__name__}: {exc}")
                continue

            for post in parsed:
                key = post["_reddit_entry_id"]
                if key not in seen_in_cycle:
                    seen_in_cycle.add(key)
                    all_parsed.append(post)

        if errors and len(errors) == len(self._feed_urls):
            raise RuntimeError("All Reddit GL feeds failed: " + "; ".join(errors))

        if not all_parsed:
            return [], None

        all_parsed.sort(key=lambda p: p["_parsed_dt"] or datetime.min.replace(tzinfo=UTC))

        prior_seen_list = list((checkpoint or {}).get("seen_entry_ids") or [])
        prior_last_id = (checkpoint or {}).get("last_seen_entry_id") or ""
        if prior_last_id and prior_last_id not in prior_seen_list:
            prior_seen_list.append(prior_last_id)
        prior_seen_set = set(prior_seen_list)

        if checkpoint is None:
            # Cold start: emit bounded recent items so baseline seeding is fast
            # while recording every currently visible entry ID as seen.
            new_posts = (
                all_parsed[-self._cold_start_limit :]
                if self._cold_start_limit > 0
                else list(all_parsed)
            )
            all_ids = [p["_reddit_entry_id"] for p in all_parsed]
        else:
            new_posts = [
                p for p in all_parsed if p["_reddit_entry_id"] not in prior_seen_set
            ]
            if not new_posts:
                logger.info("Reddit GL feeds unchanged (0 unseen entries)")
                return [], None
            all_ids = prior_seen_list + [p["_reddit_entry_id"] for p in new_posts]

        # Deduplicate while preserving chronological order, bounded to tail.
        merged_seen = list(dict.fromkeys(all_ids))[-_MAX_SEEN_IDS:]
        newest = new_posts[-1] if new_posts else all_parsed[-1]
        checkpoint_update = {
            "seen_entry_ids": merged_seen,
            "last_seen_entry_id": newest["_reddit_entry_id"],
            "last_seen_created_at": newest["created_at"],
            "last_seen_text_snippet": newest["text"][: config.CHECKPOINT_SNIPPET_MAX_CHARS],
        }

        cleaned_posts = [
            {k: v for k, v in post.items() if not k.startswith("_")}
            for post in new_posts
        ]
        logger.info("Reddit GL collected %d new post(s)", len(cleaned_posts))
        return cleaned_posts, checkpoint_update


__all__ = [
    "REDDIT_ACCOUNT",
    "RedditCollector",
    "parse_arctic_shift_json",
    "parse_reddit_atom_feed",
    "parse_reddit_feed",
]
