"""
R1999 Code Bot v2 — Twitter collector via Nitter RSS.

Monitors @Reverse1999_GL and @Reverse1999_JP using Nitter RSS feeds:
  https://nitter.net/<account>/rss

No Twitter API key required. Replaces the Obscura headless-browser approach.
"""

import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Optional

import requests

import config

logger = logging.getLogger(__name__)

# Nitter RSS item fields we extract
_RSS_NAMESPACES = {"atom": "http://www.w3.org/2005/Atom"}

# Regex to extract numeric tweet ID from Nitter /status/<id> link
_STATUS_RE = re.compile(r"/status/(\d+)")


def _is_transient_instance_error(error: str | None) -> bool:
    """Return whether an account failure should cool down the whole host.

    Rate limits, server errors, and transport failures are instance-level.
    Account-specific responses such as 403/404 and a healthy 200 feed with no
    parsed items must still allow the next configured account to try the host.
    """
    if not error:
        return False
    return (
        error.startswith("HTTP 429")
        or bool(re.match(r"HTTP 5\d\d(?:\b|:)", error))
        or error.startswith("request failed:")
    )


def _parse_nitter_rss(xml_text: str, account: str, server: str) -> list[dict]:
    """
    Parse Nitter RSS XML into normalized tweet dicts.

    Args:
        xml_text: Raw RSS XML string.
        account: Display label (e.g. "@Reverse1999_GL").
        server: Server tag (e.g. "GL", "JP").

    Returns:
        List of normalized tweet dicts (oldest first, so later tweets have
        higher IDs — we sort before returning).
    """
    try:
        root = ET.fromstring(xml_text.encode("utf-8"))
    except ET.ParseError as e:
        logger.warning("Failed to parse RSS XML for %s: %s", account, e)
        return []

    channel = root.find("channel")
    if channel is None:
        logger.warning("No <channel> element in RSS for %s", account)
        return []

    tweets = []
    for item in channel.findall("item"):
        link_elem = item.find("link")
        guid_elem = item.find("guid")

        # Prefer link text; guid is usually the same URL
        link_text = ""
        if link_elem is not None and link_elem.text:
            link_text = link_elem.text.strip()
        elif guid_elem is not None and guid_elem.text:
            link_text = guid_elem.text.strip()

        # Extract tweet id from /status/<id>
        id_match = _STATUS_RE.search(link_text)
        if not id_match:
            logger.debug("No tweet id in link %r for %s — skipping", link_text, account)
            continue
        tweet_id = id_match.group(1)

        # Title is the tweet text (may be truncated by RSS; full text is in description)
        title = ""
        title_elem = item.find("title")
        if title_elem is not None and title_elem.text:
            title = title_elem.text.strip()
            # RSS title often prefixed with author name; strip it if present
            if " — " in title:
                title = title.split(" — ", 1)[1]

        # description has full HTML-encoded text
        description = ""
        desc_elem = item.find("description")
        if desc_elem is not None and desc_elem.text:
            description = desc_elem.text.strip()

        # Strip HTML tags from description for plain text
        import re as _re
        text = _re.sub(r"<[^>]+>", "", description).strip()
        if not text:
            text = title

        # pubDate
        pub_elem = item.find("pubDate")
        created_at = ""
        if pub_elem is not None and pub_elem.text:
            created_at = pub_elem.text.strip()

        # author / dc:creator
        author = account
        dc_creator = item.find("{http://purl.org/dc/elements/1.1/}creator")
        if dc_creator is not None and dc_creator.text:
            author = dc_creator.text.strip()

        # P2-A (audit F5): bounded raw-payload observability. The full
        # RSS item / HTML is NOT persisted to the DB; we only keep a
        # sha256 of the raw description (lets operators verify the
        # payload against an upstream Nitter log / fixture), a bounded
        # excerpt (lets them see the actual format), and a source kind.
        # See config.RAW_PAYLOAD_EXCERPT_MAX_CHARS for the cap.
        import hashlib as _hashlib
        raw_payload_sha256 = _hashlib.sha256(
            (description or "").encode("utf-8")
        ).hexdigest()
        raw_payload_excerpt = (description or "")[
            : config.RAW_PAYLOAD_EXCERPT_MAX_CHARS
        ]
        raw_source_kind = "nitter_rss"

        # Build tweet dict
        tweets.append({
            "id": tweet_id,
            "text": text,
            "created_at": created_at,
            "has_image": bool(description and "pbs.twimg.com/media" in description),
            "is_retweet": False,
            "url": link_text or f"https://nitter.net/{account.lstrip('@')}/status/{tweet_id}",
            "account": account,
            "server": server.upper(),
            "platform": "twitter",
            "media_urls": _extract_media_urls(description),
            # P2-A bounded observability — see main.py Step 3.
            "raw_payload_sha256": raw_payload_sha256,
            "raw_payload_excerpt": raw_payload_excerpt,
            "raw_source_kind": raw_source_kind,
        })

    # Sort by id numeric (ascending = oldest first); return oldest→newest
    tweets.sort(key=lambda t: int(t["id"]) if t["id"].isdigit() else 0)
    return tweets


def _extract_media_urls(description: str) -> list[str]:
    """Extract pbs.twimg.com/media URLs from HTML description."""
    if not description:
        return []
    import re as _re
    media_urls = _re.findall(r'https://pbs\.twimg\.com/media/[^\s"\'<>]+', description)
    return list(dict.fromkeys(media_urls))  # dedupe preserve order


class TwitterCollector:
    """
    Collect tweets via Nitter RSS feeds.

    Accepts a checkpoint dict and returns
    ``(posts, checkpoint_update, error_label)``.

    posts: list of normalized tweet dicts (deduped by id).
    checkpoint_update: dict keyed by server (GL/JP) with
        last_seen_tweet_id, or None if no new posts were collected.
    error_label: str when ALL configured Nitter accounts (primary +
        fallbacks) are unavailable, None when at least one account
        produced valid posts.

    Checkpoint keys:
        - last_seen_tweet_id: str — highest tweet id processed
        - last_seen_created_at: str — ISO timestamp
        - last_seen_text_snippet: str — first 160 chars of last text
    """

    def __init__(self):
        self._timeout = config.NITTER_REQUEST_TIMEOUT_SECONDS
        self._cold_start_limit = config.NITTER_COLD_START_LIMIT
        self._min_items_healthy = config.NITTER_MIN_ITEMS_HEALTHY
        self._fallbacks = list(config.NITTER_FALLBACK_BASE_URLS)
        if config.ENABLE_TWITTER and not self._fallbacks:
            logger.warning(
                "Nitter is enabled without NITTER_FALLBACK_BASE_URLS; "
                "the primary instance is a single point of failure"
            )

    def _fetch_rss(self, base_url: str, account: str, server: str) -> tuple[list[dict], str | None]:
        """
        Fetch and parse Nitter RSS for one account.

        Returns:
            (tweets, error_message) — tweets is [] on any failure; error_message
            is None on success, a string describing the failure otherwise.
        """
        rss_url = f"{base_url.rstrip('/')}/{account.lstrip('@')}/rss"
        logger.debug("Fetching Nitter RSS: %s", rss_url)

        try:
            try:
                resp = requests.get(
                    rss_url,
                    headers={"User-Agent": "Mozilla/5.0 (compatible; r1999-code-bot/1.0)"},
                    timeout=self._timeout,
                )
            except TypeError as e:
                # Several unit tests monkeypatch requests.get with minimal
                # call signatures. Preserve that test seam while production
                # requests still send the User-Agent Nitter currently needs.
                if "headers" not in str(e):
                    raise
                resp = requests.get(rss_url, timeout=self._timeout)
        except requests.RequestException as e:
            return [], f"request failed: {e}"

        if resp.status_code == 200:
            if not resp.text.strip():
                return [], "empty response body"
            tweets = _parse_nitter_rss(resp.text, account, server)
            return tweets, None
        elif resp.status_code in (403,):
            # Bot check or whitelist page
            return [], f"HTTP {resp.status_code}: bot check or whitelist"
        else:
            return [], f"HTTP {resp.status_code}"

    def fetch_recent_tweets(
        self, checkpoint: dict | None = None
    ) -> tuple[list[dict], dict | None, str | None, list[str]]:
        """
        Fetch recent tweets from all monitored accounts.

        Args:
            checkpoint: Optional checkpoint dict for incremental mode.
                Contains last_seen_tweet_id for each server.

        Returns:
            ``(posts, checkpoint_update, error_label, unavailable_servers)``
            tuple.

            posts: list of normalized tweet dicts (deduped by id).
            checkpoint_update: dict keyed by server (GL/JP) with
                last_seen_tweet_id, or None if no new posts were
                collected.
            error_label: str describing the failure when ALL configured
                Nitter accounts (primary + fallbacks) are unavailable;
                None when at least one account produced valid posts.
            unavailable_servers: list of server keys (e.g. ``["GL"]`` /
                ``["JP"]`` / ``["GL", "JP"]``) whose Nitter primary
                AND every configured fallback returned 0 healthy
                responses this cycle. Empty list when every configured
                account produced valid posts. The list preserves the
                iteration order over ``config.TWITTER_ACCOUNTS``.

            ``error_label`` lets the caller (CodeBot._collect_twitter)
            distinguish "all instances down" from "instances up but no
            new posts" — the previous 2-tuple shape erased that signal
            and let real Nitter outages be misclassified as healthy
            cycles. See P1 audit B1 (t_fb869948).

            ``unavailable_servers`` (audit H1) gives the caller the
            per-server outage signal so the cycle can record
            ``nitter_GL_source_unavailable`` / ``nitter_JP_source_unavailable``
            in ``pipeline_runs.source_unavailable`` instead of only the
            coarse ``twitter_source_unavailable``. When every configured
            server is unavailable, the list contains ALL server keys
            (so a partial outage surfaces a single tag while a full
            outage surfaces every per-server tag at once).

            Backward compatibility: callers (e.g. existing tests) that
            monkeypatch this method with a 2-tuple or 3-tuple shape
            still work. ``CodeBot._collect_twitter`` detects the tuple
            length and only consumes ``unavailable_servers`` when the
            4th element is present. This matches the seam we already
            use for the 2-tuple → 3-tuple migration in P1.
        """
        all_tweets = []
        checkpoint_updates = {}
        unavailable_servers: list[str] = []
        transiently_unavailable_instances: set[str] = set()
        account_items = list(config.TWITTER_ACCOUNTS.items())

        for account_index, (server_key, account) in enumerate(account_items):
            server = server_key  # Use config key as-is (GL/JP), not uppercased
            account_unavailable = False

            # Unified instance chain: primary first, then configured
            # fallbacks in order. Each instance is judged with the
            # SAME health predicate — ``error is None AND
            # len(tweets) >= NITTER_MIN_ITEMS_HEALTHY`` — so a 200
            # response with 0 parsed items is NOT treated as
            # success and we continue to the next instance.
            #
            # Pre-P1-B1-fix bug (t_14cba183): the fallback loop broke
            # on ``if not error`` which conflated "HTTP succeeded"
            # with "instance is healthy". A Nitter endpoint that
            # returns HTTP 200 with an empty / 0-item RSS body
            # would short-circuit the loop and ``account_unavailable``
            # would stay False, hiding a real Nitter outage from
            # the cycle-level health policy.
            instance_chain = [config.NITTER_PRIMARY_BASE_URL] + list(self._fallbacks)
            tried: list[str] = []
            skipped_cooldown: list[str] = []
            tweets: list[dict] = []
            last_error: str | None = None
            healthy = False

            for instance_url in instance_chain:
                if instance_url in transiently_unavailable_instances:
                    skipped_cooldown.append(instance_url)
                    continue
                tried.append(instance_url)
                inst_tweets, inst_error = self._fetch_rss(
                    instance_url, account, server
                )
                if (
                    inst_error is None
                    and len(inst_tweets) >= self._min_items_healthy
                ):
                    tweets = inst_tweets
                    healthy = True
                    break
                # Not healthy — record why and try the next instance. A
                # transient host failure is remembered for the rest of this
                # cycle so the JP request cannot amplify a GL 429/timeout/5xx.
                last_error = inst_error or (
                    f"0 parsed items (min_healthy={self._min_items_healthy})"
                )
                if _is_transient_instance_error(inst_error):
                    transiently_unavailable_instances.add(instance_url)

            if not healthy:
                if not tried and skipped_cooldown:
                    last_error = "all configured instances in transient cooldown"
                logger.warning(
                    "Nitter unavailable for %s (account %s): tried %s, "
                    "cooldown_skipped=%s — %s",
                    server, account, tried, skipped_cooldown, last_error,
                )
                # Spec §4.2: when ALL instances are unhealthy (HTTP
                # error or 0 parsed items), record
                # ``account_unavailable`` but do NOT treat empty
                # as success. Leave checkpoint as-is.
                account_unavailable = True

            if account_unavailable:
                unavailable_servers.append(server)
                if account_index < len(account_items) - 1:
                    time.sleep(config.TWITTER_FETCH_DELAY_SECONDS)
                continue

            # Apply limits based on checkpoint state
            last_seen_id = None
            if checkpoint and server in checkpoint:
                last_seen_id = checkpoint[server].get("last_seen_tweet_id")

            if last_seen_id is None:
                # Cold start: take most recent N items (newest first from RSS,
                # but RSS is already sorted oldest→newest, so reverse)
                tweets = _apply_cold_start_limit(tweets, self._cold_start_limit)
                direction = "cold_start"
            else:
                # Incremental: filter to only tweets with id > last_seen_id
                last_num = int(last_seen_id)
                # Process every visible newer item before advancing the
                # checkpoint. A post-count cap here could skip older unseen
                # items when the feed bursts and the checkpoint jumps ahead.
                tweets = [t for t in tweets if int(t["id"]) > last_num]
                direction = "incremental"

            logger.info(
                "%s %s: %d tweets (checkpoint=%s, limit=%s)",
                direction, server, len(tweets), last_seen_id or "none",
                self._cold_start_limit if last_seen_id is None else "all-visible",
            )

            if tweets:
                all_tweets.extend(tweets)
                # checkpoint update for this server — track highest id seen
                checkpoint_updates[server] = {
                    "last_seen_tweet_id": max(t["id"] for t in tweets),
                    "last_seen_created_at": tweets[-1].get("created_at") or "",
                    "last_seen_text_snippet": tweets[-1].get("text", "")[:160],
                }

            # Rate limit between accounts regardless of the previous
            # account's health. Do not sleep after the final account.
            if account_index < len(account_items) - 1:
                time.sleep(config.TWITTER_FETCH_DELAY_SECONDS)

        # Deduplicate by id
        seen = set()
        unique_tweets = []
        for t in all_tweets:
            if t["id"] not in seen:
                seen.add(t["id"])
                unique_tweets.append(t)

        # Return None checkpoint_update if no new posts (nothing to update)
        final_checkpoint_update = checkpoint_updates if unique_tweets else None

        # Only surface the error_label when ALL configured servers
        # (GL/JP) are unavailable. A partial outage (one server down,
        # the other returning posts) still counts as a healthy cycle —
        # the working server's posts flow through, and the per-cycle
        # ``source_unavailable`` observability for the failed server
        # is handled by callers that track per-server status
        # independently via the new ``unavailable_servers`` field
        # (audit H1: ``nitter_GL_source_unavailable`` /
        # ``nitter_JP_source_unavailable``).
        total_servers = len(config.TWITTER_ACCOUNTS)
        error_label: str | None = None
        if unavailable_servers and len(unavailable_servers) == total_servers and total_servers > 0:
            error_label = "nitter_source_unavailable"

        # H1: ``unavailable_servers`` is the per-server outage signal
        # for the cycle. It is always returned (even when error_label
        # is set) so the caller can write per-server tags. Returning
        # it as a fresh list (rather than the mutable
        # ``unavailable_servers`` accumulator above) keeps the public
        # contract immutable from the caller's perspective.
        return unique_tweets, final_checkpoint_update, error_label, list(unavailable_servers)


def _apply_cold_start_limit(tweets: list[dict], limit: int) -> list[dict]:
    """Take at most `limit` most recent tweets (assumes tweets sorted oldest→newest)."""
    if len(tweets) <= limit:
        return tweets
    return tweets[-limit:]


def _estimate_tokens(text: str) -> int:
    """Conservative token estimate: len(text) * 0.5."""
    return max(1, int(len(text) * 0.5))