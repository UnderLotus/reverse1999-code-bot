"""
R1999 Code Bot v2 — LLM fine filter.

Uses environment-configured OpenAI-compatible clients with structured JSON output.
Primary provider: local/intranet multimodal endpoint.
Fallback provider: OpenRouter multimodal endpoint, when configured.

Image-embedded code extraction uses the same primary multimodal model instead of a
separate vision model.
"""

import base64
import json
import logging
import re
import time
import urllib.parse
from typing import Optional

import requests
from openai import APIError, OpenAI

import config
import storage.db as db
from llm.prompts import (
    BAHAMUT_SYSTEM_PROMPT,
    FACEBOOK_TW_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    TWITTER_GL_SYSTEM_PROMPT,
    TWITTER_JP_SYSTEM_PROMPT,
    build_prompt,
    estimate_prompt_tokens,
    select_system_prompt,
    system_prompt_from_user_prompt,
)
from llm.batching import make_batches, truncate_post_text
from collectors.bahamut_parser import parse_bahamut_section, to_extraction_results

# Re-export for test compatibility
__all__ = [
    "LLMFineFilter",
    "build_prompt",
    "SYSTEM_PROMPT",
    "TWITTER_GL_SYSTEM_PROMPT",
    "TWITTER_JP_SYSTEM_PROMPT",
    "BAHAMUT_SYSTEM_PROMPT",
    "FACEBOOK_TW_SYSTEM_PROMPT",
    "is_likely_redemption_code",
    # Module-level wrapper so tests can call the post-processor without
    # importing the LLMFineFilter class.
    "split_code_description_merge",
]  # end of __all__


# Bahamut split-section synthetic-id suffixes emitted by
# ``collectors.bahamut_collector.split_bahamut_sections``.  Posts whose id
# ends with one of these are per-server text fragments that the deterministic
# parser can fully handle without consulting an LLM.
_BAHAMUT_SPLIT_SECTION_SUFFIXES = ("_tw", "_jp", "_gl")


def _is_bahamut_split_section(post: dict) -> bool:
    """True iff this post is a Bahamut first-floor per-server split section."""
    return str(post.get("id", "")).endswith(_BAHAMUT_SPLIT_SECTION_SUFFIXES)

logger = logging.getLogger(__name__)


# ── Code-format post-validation ───────────────────────────────────────────

# Characters that strongly suggest a string is a prose event title, not a
# redemption code.  These are common in Chinese sentences and rare in codes.
_PROSE_CHARS = frozenset("的了是在有我你他她們為把被讓所對從到和與或但而則所以因此如果就")

# Regex anchored to the start of string to avoid false hits inside legitimate codes.
_RE_PHONETIC = re.compile(r"^[A-Z0-9]{4,20}$")        # e.g. SUMMER2024
_RE_DASHED   = re.compile(r"^[A-Z0-9]+[-][A-Z0-9]+$")  # e.g. ABC-XYZ
_RE_KATAKANA = re.compile(r"^[\u30a0-\u30ff\u3040-\u309f\u31f0-\u31ff]{3,}$")  # Japanese
_RE_HIRAGANA = re.compile(r"^[\u3040-\u309f]{3,}$")     # Japanese hiragana (rare in codes)
_RE_CHINESE  = re.compile(r"^[\u4e00-\u9fff]{2,20}$")  # Pure Chinese phrase
_RE_SLASH    = re.compile(r"^[^/]+/[^/]+$")             # Contains "/" (dropped)
_RE_LONG_SENTENCE = re.compile(r"^[\u4e00-\u9fff]{15,}$")  # Long Chinese sentences


def is_likely_redemption_code(code_str: str) -> bool:
    """
    Deterministic guard against non-code strings slipping into the DB.

    Returns False (reject) for:
      - Empty / placeholder strings
      - Strings containing "/"  (already filtered upstream for Bahamut)
      - Long pure-Chinese sentences (event titles / narrative fragments)
      - Chinese strings with heavy structural-particle density ("的" heuristic)
      - HTML / URL fragments
      - Strings longer than 30 chars (max code length in R1999 is ~20)

    Returns True (accept) for:
      - Short alphanumeric codes: ``SUMMER2024``, ``T10DY9VEF``
      - Uppercase + digit dashed codes: ``ABC-XYZ``
      - Japanese katakana/hiragana strings (R1999 JP codes)
      - Short Chinese phrases ≤ 10 chars without sentence structure
    """
    if not code_str or not code_str.strip():
        return False

    code_str = str(code_str).strip()

    # Hard length bound — redemption codes are never prose-length
    if len(code_str) > 30:
        return False

    # Reject obvious placeholders
    if re.match(r"^<[^>]+>$", code_str) or code_str == "...":
        return False

    # Drop strings with "/" (code+date merge artefacts)
    if "/" in code_str:
        return False

    # Drop URL / HTML fragments
    if re.search(r"https?://|www\.|\.com|\.html|<[^>]+>", code_str, re.I):
        return False

    # ── Alphanumeric codes (GL / TW Latin) ──────────────────────────────────
    if _RE_PHONETIC.match(code_str):
        return True
    if _RE_DASHED.match(code_str):
        return True

    # ── Japanese (JP server codes are often katakana) ─────────────────────────
    if _RE_KATAKANA.match(code_str):
        return True
    if _RE_HIRAGANA.match(code_str):
        return True

    # ── Pure Chinese phrase ───────────────────────────────────────────────────
    if _RE_CHINESE.match(code_str):
        # Long Chinese sentences are almost certainly event titles, not codes.
        if _RE_LONG_SENTENCE.match(code_str):
            return False
        # Heuristic: count structural particles that appear in prose but rarely
        # in short redemption phrases.
        particle_count = sum(1 for ch in code_str if ch in _PROSE_CHARS)
        # "的" is the strongest signal — it almost never appears in a real code.
        if code_str.count("的") >= 2:
            return False
        # A single "的" in a string of 8+ chars is very suspicious —
        # real redemption codes are compact; event titles are descriptive.
        if code_str.count("的") >= 1 and len(code_str) >= 8:
            return False
        # Even without "的", strings with one particle AND 7+ chars look like
        # promotional/event language (e.g. "夏日活動的獎勵置換", "登入就送免費石頭").
        if particle_count >= 1 and len(code_str) >= 7:
            return False
        # Multiple particles (了,是,在,有,etc.) suggest a sentence.
        if particle_count >= 2:
            return False
        return True

    # Fallback: accept anything that passed the cheap checks above.
    # (handles mixed CJK+Latin codes like "雨季通行2024")
    return True

# JSON schema enforced via OpenRouter's response_format or via prompt
RESPONSE_SCHEMA = {
    "type": "json_object",
    "schema": {
        "type": "object",
        "properties": {
            "codes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "post_id": {"type": "string"},
                        "has_code": {"type": "boolean"},
                        "codes_found": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "server": {
                            "type": "string",
                            "enum": ["GL", "EN", "JP", "TW", "UNKNOWN"],
                        },
                        "reward_description": {"type": "string"},
                        "expiry_hint": {"type": "string"},
                        "code_in_image": {"type": "boolean"},
                        "confidence": {
                            "type": "number",
                            "minimum": 0,
                            "maximum": 1,
                        },
                        "source_url": {"type": "string"},
                    },
                    "required": ["post_id", "has_code", "codes_found", "server"],
                },
            }
        },
    },
}


def split_code_description_merge(results: list[dict]) -> list[dict]:
    """
    Module-level wrapper around
    ``LLMFineFilter._split_code_description_merge``.

    The post-processor is implemented as a classmethod so it can share
    state with the rest of the fine-filter pipeline. This thin wrapper
    is exported in ``__all__`` so tests and direct callers can use it
    without instantiating the filter class.

    See ``LLMFineFilter._split_code_description_merge`` for the
    full design notes (separator ordering, reward/expiry marker
    lists, JP / GL preservation guarantees).
    """
    return LLMFineFilter._split_code_description_merge(results)


class LLMFineFilter:
    """LLM-powered fine filter for code extraction."""

    def __init__(self):
        self._client = None
        self._fallback_client = None
        self._init_clients()
        # Per-call failure tracking. Reset on every extract_codes() entry so
        # callers can read these after a call to know whether the LLM step
        # completed cleanly. Used by main.run_cycle() to fail-closed when the
        # LLM step lost batches (task t_f8b16b11 Blocker 1 / F2).
        self.last_extraction_failures: list[dict] = []
        self.last_batches_attempted: int = 0
        self.last_batches_succeeded: int = 0
        # Per-call attribution counters. Bahamut split sections enter this
        # class through the LLM dispatch boundary but are normally handled by
        # the deterministic parser before any model request is made.
        self.last_bahamut_parser_rows: int = 0
        self.last_llm_input_posts: int = 0
        self.last_llm_result_rows: int = 0

    @staticmethod
    def _build_client(base_url: str, api_key: str, timeout: float | None = None):
        """Build an OpenAI-compatible client with optional timeout."""
        kwargs = {"base_url": base_url, "api_key": api_key}
        if timeout is not None:
            kwargs["timeout"] = timeout
        return OpenAI(**kwargs)

    def _init_clients(self):
        if config.LLM_PRIMARY_BASE_URL and config.LLM_PRIMARY_MODEL:
            self._client = self._build_client(
                base_url=config.LLM_PRIMARY_BASE_URL,
                api_key=config.LLM_PRIMARY_API_KEY,
                timeout=config.LLM_TIMEOUT_SECONDS,
            )
        else:
            logger.warning(
                "LLM_PRIMARY_BASE_URL or LLM_PRIMARY_MODEL not set; "
                "LLM fine filter is a stub."
            )

        if (
            config.LLM_FALLBACK_BASE_URL
            and config.LLM_FALLBACK_API_KEY
            and config.LLM_FALLBACK_MODEL
        ):
            self._fallback_client = self._build_client(
                base_url=config.LLM_FALLBACK_BASE_URL,
                api_key=config.LLM_FALLBACK_API_KEY,
                timeout=config.LLM_TIMEOUT_SECONDS,
            )

    def extract_codes(self, posts: list[dict]) -> list[dict]:
        """
        Extract redemption codes from candidate posts.

        Bahamut first-floor per-server split-section posts (id ending in
        ``_tw`` / ``_jp`` / ``_gl``) are handled by the deterministic
        ``collectors.bahamut_parser`` first; only posts the parser could not
        extract from are sent to the LLM.  This is the dual-track design
        (deterministic primary, LLM fallback) for Bahamut.

        Other posts (Twitter GL/JP, Facebook TW, Bahamut fallback posts) are
        sent to the LLM as before.

        Posts are batched by token count before being sent.  Each batch is
        retried independently on transient failures.

        For posts flagged as code_in_image or has_image=True, also runs
        multimodal extraction on any associated images to recover code text.

        Args:
            posts: List of post dicts (passed through coarse filter).

        Returns:
            List of extraction result dicts (schema matches
            the 'codes' array from the LLM output).
        """
        # Reset per-call state at the top of every extraction so callers
        # always read the result of the most recent call (t_f8b16b11 F2).
        self.last_extraction_failures = []
        self.last_batches_attempted = 0
        self.last_batches_succeeded = 0
        self.last_bahamut_parser_rows = 0
        self.last_llm_input_posts = 0
        self.last_llm_result_rows = 0
        # t_7ba66bcd: Bahamut deterministic parser-handled post IDs. The
        # caller (``main.py``) reads this AFTER the insert loop completes
        # so it can persist a parser-handled completion marker per post.
        # The marker MUST only land in ``llm_extraction_attempts`` after
        # the canonical extracted_codes / provenance rows are safely
        # written; persisting it earlier would turn a crash into permanent
        # data loss (the post would be skipped on the next cycle while
        # its codes never made it into the publish queue).
        # Empty for non-Bahamut inputs — Wikiru / Fandom / Pocket Tactics /
        # Facebook all run their deterministic pre-parse inline in
        # ``main.py`` and own their own marker bookkeeping.
        self.last_parser_handled_ids: set[str] = set()

        # ── Step 1: deterministic Bahamut split-section pre-parse ─────────
        # Posts whose id ends in _tw / _jp / _gl are per-server text fragments
        # emitted by the Bahamut collector.  The deterministic parser is the
        # primary extractor for them.  Any post the parser cannot handle (zero
        # codes extracted) falls through to the LLM as a fallback.
        parser_results: list[dict] = []
        remaining_posts: list[dict] = []
        parser_handled_ids: set[str] = set()
        for post in posts:
            if _is_bahamut_split_section(post):
                pairs = parse_bahamut_section(
                    str(post.get("text", "")),
                    str(post.get("server", "")),
                )
                if pairs:
                    parser_results.extend(to_extraction_results(pairs, post))
                    parser_handled_ids.add(str(post.get("id", "")))
                    logger.info(
                        "Deterministic parser extracted %d codes for %s (%s)",
                        len(pairs),
                        post.get("id", ""),
                        post.get("server", ""),
                    )
                    continue
                # Parser returned no codes; fall through to LLM.
                logger.info(
                    "Deterministic parser found 0 codes for %s; falling back to LLM",
                    post.get("id", ""),
                )
            remaining_posts.append(post)

        self.last_bahamut_parser_rows = len(parser_results)
        self.last_llm_input_posts = len(remaining_posts)

        if not remaining_posts:
            # All posts were deterministically parsed; no LLM work needed.
            self._batches_count = 0
            # t_7ba66bcd: snapshot parser-handled IDs before the
            # early-return so the caller's mark_parser_handled write
            # still runs in this branch (every post that the
            # deterministic parser emitted is handled).
            self.last_parser_handled_ids = set(parser_handled_ids)
            return parser_results

        if not self._client:
            # No posts were parser-handled (the parser returned zero codes for
            # every split-section post) and no LLM client is configured.  This
            # is a hard failure — surface a synthetic entry so callers can
            # fail-closed (t_f8b16b11 F2).
            if not parser_results:
                logger.info(
                    "LLMFineFilter stub: returning empty results (primary LLM not configured)."
                )
                self.last_extraction_failures = [
                    {
                        "batch_index": 0,
                        "post_ids": [str(p.get("id", "")) for p in remaining_posts],
                        "primary_error": "primary LLM client not configured",
                        "fallback_error": None,
                    }
                ]
                self.last_batches_attempted = 0
                self.last_batches_succeeded = 0
                self._batches_count = 0
                # t_7ba66bcd: parser-handled snapshot — empty in this
                # branch because every post fell through to LLM and the
                # parser emitted zero rows for them.
                self.last_parser_handled_ids = set(parser_handled_ids)
                return []
            # Parser handled some posts but other posts still need the LLM.
            # Surface a synthetic failure so the cycle fails-closed; the
            # parser results are also returned so they are not lost.
            logger.info(
                "LLMFineFilter stub: returning %d parser results + synthetic failure for "
                "%d remaining posts (primary LLM not configured).",
                len(parser_results),
                len(remaining_posts),
            )
            self.last_extraction_failures = [
                {
                    "batch_index": 0,
                    "post_ids": [str(p.get("id", "")) for p in remaining_posts],
                    "primary_error": "primary LLM client not configured",
                    "fallback_error": None,
                }
            ]
            self.last_batches_attempted = 0
            self.last_batches_succeeded = 0
            self._batches_count = 0
            # t_7ba66bcd: parser-handled snapshot — only the posts the
            # deterministic parser actually handled (those that emitted
            # at least one row) are marked, even though the LLM step
            # surfaces a synthetic failure for the remaining posts.
            self.last_parser_handled_ids = set(parser_handled_ids)
            return parser_results

        all_results: list[dict] = list(parser_results)

        grouped_posts: dict[str, list[dict]] = {}
        for post in remaining_posts:
            system_prompt = select_system_prompt([post])
            grouped_posts.setdefault(system_prompt, []).append(post)

        batches_with_prompts: list[tuple[list[dict], str]] = []
        for system_prompt, group in grouped_posts.items():
            for batch in make_batches(group, system_prompt=system_prompt):
                batches_with_prompts.append((batch, system_prompt))

        self._batches_count = len(batches_with_prompts)
        batch_index = 0

        for batch, system_prompt in batches_with_prompts:
            # Extract post_ids for attempt tracking before any truncation
            post_ids = [post["id"] for post in batch]

            # Defensive re-check: truncate any posts that somehow still exceed
            # the limit (e.g. if make_batches was called with pre-truncated posts)
            truncated_posts = []
            for post in batch:
                est = estimate_prompt_tokens([post], system_prompt)
                if est > config.LLM_MAX_INPUT_TOKENS:
                    post = truncate_post_text(post, system_prompt=system_prompt)
                truncated_posts.append(post)

            user_prompt = build_prompt(truncated_posts)
            batch_index += 1
            self.last_batches_attempted += 1
            batch_failed = False
            primary_error: str | None = None
            fallback_error: str | None = None

            try:
                response = self._call_llm_with_retry(
                    user_prompt,
                    model=config.LLM_PRIMARY_MODEL,
                    client=self._client,
                    batch_index=batch_index,
                    post_ids=post_ids,
                    system_prompt=system_prompt,
                )
                results = self._parse_response(response)
                results = self._apply_bahamut_context_server_rules(
                    results,
                    truncated_posts,
                    system_prompt,
                )
                self._apply_source_server_rules(results, system_prompt)
                results = self._validate_codes_substring(
                    results, truncated_posts, system_prompt
                )
                # Deterministic safety net for the separator semantic rule.
                # Runs BEFORE _filter_non_code_strings so the post-split
                # left side is the candidate that enters the prose filter.
                results = self._split_code_description_merge(results)
                results = self._filter_non_code_strings(results)
                results = self._apply_bahamut_split_server_rules(
                    results, truncated_posts, system_prompt
                )
            except Exception as e:
                primary_error = f"{type(e).__name__}: {e}"
                logger.warning("Primary LLM batch %d failed: %s", batch_index, e)
                if self._fallback_client:
                    try:
                        logger.info(
                            "Trying fallback model %s for batch %d",
                            config.LLM_FALLBACK_MODEL,
                            batch_index,
                        )
                        response = self._call_llm_with_retry(
                            user_prompt,
                            model=config.LLM_FALLBACK_MODEL,
                            client=self._fallback_client,
                            batch_index=batch_index,
                            post_ids=post_ids,
                            system_prompt=system_prompt,
                        )
                        results = self._parse_response(response)
                        results = self._apply_bahamut_context_server_rules(
                            results,
                            truncated_posts,
                            system_prompt,
                        )
                        self._apply_source_server_rules(results, system_prompt)
                        results = self._validate_codes_substring(
                            results, truncated_posts, system_prompt
                        )
                        results = self._split_code_description_merge(results)
                        results = self._filter_non_code_strings(results)
                        results = self._apply_bahamut_split_server_rules(
                            results, truncated_posts, system_prompt
                        )
                    except Exception as e2:
                        fallback_error = f"{type(e2).__name__}: {e2}"
                        logger.error(
                            "Fallback LLM also failed for batch %d: %s", batch_index, e2
                        )
                        results = []
                        batch_failed = True
                else:
                    fallback_error = "no fallback client configured"
                    results = []
                    batch_failed = True

            if batch_failed:
                # Surface the failure so callers can fail-closed (t_f8b16b11 F2).
                self.last_extraction_failures.append({
                    "batch_index": batch_index,
                    "post_ids": list(post_ids),
                    "primary_error": primary_error,
                    "fallback_error": fallback_error,
                })
            else:
                self.last_batches_succeeded += 1
            all_results.extend(results)

        # ── Step 2: Multimodal extraction for image posts ─────────────────
        vision_results = self._extract_codes_from_images(posts)

        # Merge: image results supplement existing results.
        # Image results take priority for code_in_image fields.
        for vision_item in vision_results:
            matched = False
            for existing in all_results:
                if existing["post_id"] == vision_item["post_id"]:
                    if existing.get("code_in_image") and not existing.get("codes_found"):
                        existing["codes_found"] = vision_item.get("codes_found", [])
                        existing["has_code"] = bool(vision_item.get("codes_found"))
                        existing["confidence"] = max(
                            existing.get("confidence", 0) or 0,
                            vision_item.get("confidence", 0) or 0,
                        )
                    matched = True
                    break
            if not matched:
                all_results.append(vision_item)

        # Count the final non-parser result rows after multimodal merging.
        # Vision output that enriches an existing row does not create a second
        # row; a new vision-only result does.
        self.last_llm_result_rows = len(all_results) - len(parser_results)

        # t_7ba66bcd: surface Bahamut parser-handled post IDs to the
        # caller. The main.py insert loop reads this AFTER its insert
        # has committed, then calls ``db.mark_parser_handled(post_id,
        # "bahamut")`` per post. Doing the marker write here would be
        # wrong: a crash between the parser emit and the insert would
        # leave the post marked "complete" while its extracted_codes /
        # provenance rows never landed — production would silently drop
        # every Bahamut code on the next cycle (the original
        # production-run-120 regression). Snapshotting the IDs into
        # the instance attribute here is the natural seam — the
        # deterministic parser results are already in ``all_results``
        # at this point, and the caller still has to perform the
        # insert + provenance writes before persisting the marker.
        self.last_parser_handled_ids = set(parser_handled_ids)

        return all_results

    @classmethod
    def _apply_bahamut_split_server_rules(
        cls,
        results: list[dict],
        posts: list[dict],
        system_prompt: str,
    ) -> list[dict]:
        """
        For Bahamut split-section posts: forcibly override each result's server
        with the server from the corresponding input post.

        Scope: this rule applies ONLY to *truly split-section* posts — those
        whose id ends in ``_tw``, ``_jp``, or ``_gl``. The Bahamut collector
        emits these synthetic ids from ``split_bahamut_sections`` when the
        first-floor post is cleanly split into per-server sections; the
        section's own server is then the structural source of truth.

        Out of scope (do NOT override):
          - Unsplit mixed-label posts (id like ``bh_<hash>`` with no suffix):
            the LLM inferred the per-code server from in-text labels
            (台服 / 日服 / 國際服). Overwriting all of them with the post's
            server='TW' would lose JP and GL codes.
          - Fallback posts (id ends in ``_fallback``): treated as a single
            mixed server post; context-inferred servers are preserved.

        Applied AFTER all other normalization so it cannot be undone.
        """
        if system_prompt != BAHAMUT_SYSTEM_PROMPT:
            return results

        # Server-suffixes that mark a post as a real split section. These
        # match the synthetic ids produced by
        # ``collectors.bahamut_collector.split_bahamut_sections``.
        _SPLIT_SECTION_SUFFIXES = ("_tw", "_jp", "_gl")

        post_server_by_id = {str(p.get("id", "")): str(p.get("server", "")) for p in posts}
        for item in results:
            post_id = str(item.get("post_id", ""))
            # Skip anything that is NOT a real split section:
            #   - fallback posts (their server='TW' would clobber per-code
            #     context-inferred servers)
            #   - unsplit mixed-label posts (id has no _tw/_jp/_gl suffix;
            #     the post was NOT split by the collector, so its own
            #     server is the forum default and per-code servers come
            #     from the LLM's context labels).
            if not post_id.endswith(_SPLIT_SECTION_SUFFIXES):
                continue
            actual_server = post_server_by_id.get(post_id)
            if actual_server:
                item["server"] = actual_server

        return results

    @staticmethod
    def _infer_bahamut_server_from_context(text: str, code: str) -> str | None:
        """Infer Bahamut server from the closest structural label before a code."""
        if not text or not code:
            return None
        pos = text.find(code)
        if pos < 0:
            return None
        prefix = text[:pos]
        labels = {
            "台服": "TW",
            "台版": "TW",
            "台灣服": "TW",
            "日服": "JP",
            "日本服": "JP",
            "國際服": "GL",
            "國際版": "GL",
        }
        best_idx = -1
        best_server = None
        for label, server in labels.items():
            idx = prefix.rfind(label)
            if idx > best_idx:
                best_idx = idx
                best_server = server
        return best_server

    @staticmethod
    def _is_bahamut_reward_title_not_code(text: str, code: str) -> bool:
        """Return True for reward-title snippets that a model may mistake for codes."""
        if not text or not code:
            return False
        pos = text.find(code)
        if pos < 0:
            return False
        after = text[pos + len(code): pos + len(code) + 12]
        before = text[max(0, pos - 24):pos]
        if "報酬内容" in after and "兌換碼" not in before and "兌換碼" not in text[max(0, pos - 40):pos]:
            return True
        return False

    @classmethod
    def _apply_bahamut_context_server_rules(
        cls,
        results: list[dict],
        posts: list[dict],
        system_prompt: str,
    ) -> list[dict]:
        """Use Bahamut structural labels to normalize per-code server values."""
        if system_prompt != BAHAMUT_SYSTEM_PROMPT:
            return results

        text_by_id = {str(post.get("id", "")): str(post.get("text", "")) for post in posts}
        normalized: list[dict] = []
        for item in results:
            codes = item.get("codes_found", [])
            if not isinstance(codes, list) or not codes:
                normalized.append(item)
                continue

            post_id = str(item.get("post_id", ""))
            text = text_by_id.get(post_id, "")
            code_entries: list[tuple[str, str | None, bool]] = []
            for code in codes:
                code_text = str(code).strip()
                if not code_text:
                    continue
                inferred_server = cls._infer_bahamut_server_from_context(text, code_text)
                filtered = cls._is_bahamut_reward_title_not_code(text, code_text)
                code_entries.append((code_text, inferred_server, filtered))

            if not any(inferred or filtered for _code, inferred, filtered in code_entries):
                normalized.append(item)
                continue

            split_codes = len(code_entries) > 1
            for code_text, inferred_server, filtered in code_entries:
                if filtered:
                    continue
                if split_codes:
                    per_code = dict(item)
                    per_code["codes_found"] = [code_text]
                else:
                    per_code = item
                if inferred_server:
                    per_code["server"] = inferred_server
                normalized.append(per_code)
            if not normalized or normalized[-1] is not item:
                continue
        return normalized

    @staticmethod
    def _apply_source_server_rules(results: list[dict], system_prompt: str) -> list[dict]:
        """Normalize server labels after source-specific extraction."""
        for item in results:
            server = str(item.get("server", "UNKNOWN")).upper()
            if system_prompt == TWITTER_GL_SYSTEM_PROMPT:
                item["server"] = "GL"
            elif system_prompt == TWITTER_JP_SYSTEM_PROMPT:
                item["server"] = "JP"
            elif system_prompt == FACEBOOK_TW_SYSTEM_PROMPT:
                item["server"] = "TW"
            elif server == "EN":
                item["server"] = "GL"
            elif server in {"GL", "JP", "TW"}:
                item["server"] = server
            else:
                item["server"] = "UNKNOWN"
        return results

    # ── Separator semantic rule: deterministic safety net ──────────────
    # The LLM is told the rule via ``SEPARATOR_SEMANTIC_RULE`` in
    # ``llm/prompts.py``. The LLM may still occasionally combine a code
    # with the surrounding reward / expiry description (e.g.
    # ``CSR5TVYF — 補給小福利``) when it cannot decide which side is the
    # redeemable token. This guard catches those cases deterministically.
    #
    # Design constraints (from the v1.0 research + acceptance conditions):
    #   * Only split when the right-hand side of a separator carries a
    #     reward / expiry / usage semantic marker — never ASCII-only and
    #     never "see dash, split".
    #   * Preserve JP kana/kanji codes (e.g. ``眠らぬ夜``) and GL
    #     English phrase-like codes (e.g. ``FINALTOUCH``,
    #     ``HUMMINGBIRDHEART``) which never carry a separator.

    # Ordered from "safest" (rare in real codes) to "most aggressive"
    # (common in codes as internal punctuation). The matcher tries them
    # in order and only splits when the chosen separator is followed by
    # a recognized semantic marker on the right.
    _CODE_DESCRIPTION_SEPARATORS: tuple[str, ...] = (
        "—",   # em dash (rare in code text)
        "–",   # en dash
        "：",  # full-width colon
        "※",   # Japanese note marker
        "｜",  # full-width pipe
        "|",   # ASCII pipe
        "（",  # full-width left paren
        "(",   # ASCII left paren
        "\n",  # newline (multi-line)
        ":",   # ASCII colon (used in label-before-code too; risky)
        "-",   # ASCII hyphen (also valid in codes like ABC-XYZ; riskiest)
    )

    # Reward semantic markers. These are NOT code text; if any of them
    # appear on the right side of a separator, that side is reward /
    # benefit description and must be split out.
    _REWARD_MARKERS: tuple[str, ...] = (
        # Traditional / Simplified Chinese
        "福利", "補給", "獎勵", "報酬", "贈品", "優惠", "獎賞",
        "奖励", "礼包", "奖赏", "报酬", "优惠", "补给",
        # Japanese
        "報酬内容", "特典", "報酬", "交換", "アイテム", "プレゼント",
        # English
        "reward", "rewards", "bonus", "gift", "item", "present",
        "benefit", "claim",
    )

    # Expiry semantic markers. Same logic — if any of them appear on the
    # right side of a separator, push the right side into ``expiry_hint``.
    _EXPIRY_MARKERS: tuple[str, ...] = (
        # Traditional / Simplified Chinese
        "使用期限", "領取期限", "兌換期限", "有效期限", "截止", "過期",
        "使用截止", "兑换期限", "有效期限至",
        # Japanese
        "使用期限", "有効期限", "期日", "まで",
        # English
        "expires", "expiry", "until", "deadline", "valid until",
        "valid through", "void after",
    )

    # Label / reward wording markers.  When these appear on the LEFT
    # side of a candidate separator, the left side is a label /
    # description, not a redemption code — the post-processor must
    # NOT split in a way that emits the label into ``codes_found``.
    # The label-before-code guard below uses this list to detect the
    # pattern ``請收下補給福利：T7DY9VEF`` and bail out instead of
    # splitting on the ``：``.
    _LABEL_WORDING_MARKERS: tuple[str, ...] = (
        # Traditional Chinese
        "福利", "補給", "獎勵", "報酬", "贈品", "優惠", "獎賞",
        "請收下", "請領取", "收下", "領取", "兌換碼", "序號",
        # Simplified Chinese
        "奖励", "礼包", "奖赏", "报酬", "优惠", "补给", "兑换码",
        # Japanese (label-style phrasing)
        "特典", "報酬内容",
        # English label-style phrasing — same intent.
        "rewards", "reward", "bonus", "gift", "item",
    )

    # Anchored at start, with optional internal dashes, mirrors the
    # shape of a redemption token (``CSR5TVYF``, ``ABC-XYZ``).  Used by
    # the label-before-code guard to confirm the RIGHT side of a
    # separator carries the actual redeemable token.
    _RE_CODE_TOKEN_START = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{3,19}")

    @classmethod
    def _classify_right_side(cls, right: str) -> str | None:
        """
        Return ``"reward"``, ``"expiry"``, or ``None`` based on whether the
        given right-hand-side text contains a recognized semantic marker.

        ``right`` is the text after the chosen separator (already
        trimmed).  Comparison is case-insensitive so that English
        markers like ``REWARD`` or ``Until`` still match.
        """
        if not right:
            return None
        right_lower = right.lower()
        for marker in cls._EXPIRY_MARKERS:
            if marker in right or marker.lower() in right_lower:
                return "expiry"
        for marker in cls._REWARD_MARKERS:
            if marker in right or marker.lower() in right_lower:
                return "reward"
        return None

    @classmethod
    def _left_has_label_wording(cls, left: str) -> bool:
        """
        Return ``True`` if ``left`` contains wording that strongly
        indicates it is a label / reward description rather than a
        redemption code (e.g. ``請收下補給福利``, ``补给福利``).

        Used by the label-before-code guard in ``_split_one_code_value``
        to prevent the post-processor from emitting the LEFT side as
        the code when the structure is ``label : code [expiry]``.
        """
        if not left:
            return False
        for marker in cls._LABEL_WORDING_MARKERS:
            if marker in left:
                return True
        return False

    @staticmethod
    def _right_starts_with_code_token(right: str) -> bool:
        """
        Return ``True`` if ``right`` begins with a token shaped like a
        redemption code (alphanumeric, optionally hyphenated, 4–20
        characters).  Used to confirm the RIGHT side of a candidate
        separator carries the actual redeemable token, so the
        label-before-code guard can refuse to split.

        ``rewards: Clear Drop ×240`` matches (``rewards`` is a
        7-letter run), so this check is only meaningful when paired
        with ``_left_has_label_wording`` — the guard requires BOTH
        conditions before refusing to split.
        """
        if not right:
            return False
        return bool(LLMFineFilter._RE_CODE_TOKEN_START.match(right))

    @staticmethod
    def _find_ascii_hyphen_separator(value: str) -> int | None:
        """
        Find the FIRST ASCII hyphen in ``value`` whose immediate left
        or right character is whitespace.  Returns the index, or
        ``None`` if no such hyphen exists.

        ASCII hyphens embedded inside a hyphenated code token
        (``FINAL-TOUCH``, ``ABC-XYZ``) have NO adjacent whitespace and
        are skipped — so legitimate hyphenated codes are not cut by
        the post-processor.

        This replaces ``value.find("-")`` for the ASCII-hyphen
        separator.  Calling ``value.find("-")`` would always return
        the leftmost hyphen, including the ones inside hyphenated
        codes, which is exactly the failure mode flagged by the v1.0
        audit (Blocker 2: ``FINAL-TOUCH - rewards`` cut at the
        internal dash into ``codes_found=['FINAL']``).
        """
        for i, ch in enumerate(value):
            if ch != "-":
                continue
            prev_ch = value[i - 1] if i > 0 else ""
            next_ch = value[i + 1] if i + 1 < len(value) else ""
            if prev_ch.isspace() or next_ch.isspace():
                return i
        return None

    @classmethod
    def _split_one_code_value(cls, value: str) -> tuple[str, str, str] | None:
        """
        Try to split ``value`` into ``(left_code, right_text, kind)``.

        Returns ``None`` if ``value`` has no recognized separator followed
        by a semantic marker.  Returns ``None`` if the left side is empty
        after trimming (defensive — would produce an empty code).

        The first (leftmost, top-priority) separator that has a semantic
        marker on its right side wins. We do NOT use ASCII-only or
        "see dash, split" heuristics.

        Label-before-code guard: if the LEFT side of the candidate
        separator contains reward / label wording AND the RIGHT side
        starts with a plausible code token, this function does NOT
        split at this separator.  The structure is
        ``label <sep> code [expiry]`` and inverting it would put the
        label wording into ``codes_found`` — the exact failure mode
        flagged by the v1.0 audit (Blocker 1:
        ``請收下補給福利：T7DY9VEF 領取期限至 2026/5/31`` cut into
        ``codes_found=['請收下補給福利']``).
        """
        if not value or not value.strip():
            return None
        for sep in cls._CODE_DESCRIPTION_SEPARATORS:
            # ASCII hyphen needs whitespace-adjacency selection;
            # other separators always use leftmost occurrence.
            if sep == "-":
                idx = cls._find_ascii_hyphen_separator(value)
                if idx is None:
                    continue
            else:
                idx = value.find(sep)
                if idx < 0:
                    continue
            left = value[:idx].strip()
            right = value[idx + len(sep):].strip()
            if not left or not right:
                # Separator present but one side empty — nothing to split.
                continue
            # Label-before-code guard.  If LEFT is label/reward wording
            # and RIGHT starts with a code-shaped token, the structure
            # is ``label <sep> code [...]`` — inverting the split
            # would emit the label as code and contaminate the DB.
            # Skip this separator and try the next one (or fall
            # through to leave the entry intact).
            if cls._left_has_label_wording(left) and cls._right_starts_with_code_token(right):
                continue
            kind = cls._classify_right_side(right)
            if kind is None:
                # No semantic marker on the right — do NOT split.
                # This is what keeps ABC-XYZ, FINAL-TOUCH, and similar
                # legitimate hyphenated codes intact.
                continue
            return left, right, kind
        return None

    @classmethod
    def _split_code_description_merge(
        cls,
        results: list[dict],
    ) -> list[dict]:
        """
        Deterministic safety net for the separator semantic rule.

        For each result, examine every entry in ``codes_found``.  If an
        entry looks like ``<code> <separator> <description>`` and the
        description on the right carries a reward or expiry semantic
        marker, split it:

        * Left side becomes the new code (replaces the combined entry).
        * Right side is appended to ``reward_description`` (reward kind)
          or ``expiry_hint`` (expiry kind), preserving any pre-existing
          text in those fields.

        Entries without a separator, or with a separator whose right
        side carries no semantic marker, are left unchanged.  This is
        what preserves JP kana/kanji codes (``眠らぬ夜``) and GL
        English phrase-like codes (``FINALTOUCH``,
        ``HUMMINGBIRDHEART``) which never carry a separator in the
        first place.

        Applied to all four sources (Facebook TW, Twitter JP/GL,
        Bahamut) because the same semantic rule applies everywhere.
        Bahamut-specific substring validation runs after this, so a
        split that breaks a Bahamut substring anchor is still caught
        downstream.

        Non-string entries in ``codes_found`` (e.g. ``None`` or stray
        dicts from a malformed LLM payload) are normalized to empty
        strings and skipped — they cannot be valid codes and they must
        not crash the loop.
        """
        cleaned: list[dict] = []
        for item in results:
            codes = item.get("codes_found", [])
            if not isinstance(codes, list):
                cleaned.append(item)
                continue

            new_codes: list[str] = []
            reward_parts: list[str] = []
            expiry_parts: list[str] = []
            split_occurred = False
            list_normalized = False

            for raw_code in codes:
                # Normalize non-string entries defensively so the rest
                # of the pipeline never sees a None / dict leak.
                if raw_code is None or not isinstance(raw_code, str):
                    list_normalized = True
                    continue
                code_str = raw_code.strip()
                if not code_str:
                    list_normalized = True
                    continue
                split = cls._split_one_code_value(code_str)
                if split is None:
                    new_codes.append(code_str)
                    continue
                left, right, kind = split
                new_codes.append(left)
                if kind == "reward":
                    reward_parts.append(right)
                else:  # kind == "expiry"
                    expiry_parts.append(right)
                split_occurred = True

            if not split_occurred and not list_normalized:
                cleaned.append(item)
                continue

            new_item = dict(item)
            new_item["codes_found"] = new_codes
            if reward_parts:
                existing = str(new_item.get("reward_description", "") or "").strip()
                additions = " / ".join(reward_parts)
                new_item["reward_description"] = (
                    f"{existing} {additions}" if existing else additions
                ).strip()
            if expiry_parts:
                existing = str(new_item.get("expiry_hint", "") or "").strip()
                additions = " / ".join(expiry_parts)
                new_item["expiry_hint"] = (
                    f"{existing} {additions}" if existing else additions
                ).strip()
            # Confidence can dip slightly when we had to repair a merged
            # candidate, but the LLM's stated confidence still
            # applies. Leave it untouched so downstream reporting keeps
            # the original signal.
            cleaned.append(new_item)

        return cleaned

    @staticmethod
    def _filter_non_code_strings(results: list[dict]) -> list[dict]:
        """
        Reject extracted codes that are prose / event titles, not redemption codes.

        Applied after _validate_codes_substring to all sources (including
        Facebook TW which produced the B2 false-positive).  Uses the
        deterministic is_likely_redemption_code() guard.
        """
        cleaned: list[dict] = []
        for item in results:
            codes = item.get("codes_found", [])
            if not isinstance(codes, list):
                codes = []

            valid = [c for c in codes if is_likely_redemption_code(str(c))]
            if not valid and codes:
                # All codes were filtered → keep result with has_code=False
                item = dict(item)
                item["codes_found"] = []
                item["has_code"] = False
                cleaned.append(item)
                continue

            item = dict(item)
            item["codes_found"] = valid
            if not valid:
                item["has_code"] = False
            cleaned.append(item)

        return cleaned

    @classmethod
    def _validate_codes_substring(
        cls,
        results: list[dict],
        posts: list[dict],
        system_prompt: str,
    ) -> list[dict]:
        """
        Post-process extracted codes to enforce substring-validity.

        For Bahamut posts (pre-split into sections), rejects any code that:
          - is a placeholder-like string (<...>, ...)
          - contains '/'
          - is not a verbatim substring of the section text

        For all sources, rejects placeholders and ellipsis.
        """
        if system_prompt != BAHAMUT_SYSTEM_PROMPT:
            # Light cleanup for non-Bahamut sources: drop obvious placeholders
            cleaned: list[dict] = []
            for item in results:
                codes = item.get("codes_found", [])
                if not isinstance(codes, list):
                    codes = []
                valid = [
                    c for c in codes
                    if c and c != "..." and not re.match(r"^<[^>]+>$", str(c))
                ]
                if valid or not codes:
                    item = dict(item)
                    item["codes_found"] = valid
                    if not valid:
                        item["has_code"] = False
                    cleaned.append(item)
            return cleaned

        # Bahamut: strict substring validation
        text_by_id = {str(p.get("id", "")): str(p.get("text", "")) for p in posts}
        cleaned: list[dict] = []
        for item in results:
            post_id = str(item.get("post_id", ""))
            section_text = text_by_id.get(post_id, "")
            codes = item.get("codes_found", [])
            if not isinstance(codes, list):
                codes = []

            valid = []
            for code in codes:
                code_str = str(code).strip()
                if not code_str:
                    continue
                # Drop placeholder-like strings
                if code_str == "..." or re.match(r"^<[^>]+>$", code_str):
                    logger.debug("Dropping placeholder code %r for post %s", code_str, post_id)
                    continue
                # Drop codes containing '/' (code+date merges)
                if "/" in code_str:
                    logger.debug("Dropping slash-containing code %r for post %s", code_str, post_id)
                    continue
                # Must be a verbatim substring of the section text
                if code_str not in section_text:
                    logger.debug(
                        "Dropping code %r: not found in section text for post %s",
                        code_str, post_id,
                    )
                    continue
                valid.append(code_str)

            if not valid and codes:
                # All codes were filtered out — keep result with has_code=False
                item = dict(item)
                item["codes_found"] = []
                item["has_code"] = False
                cleaned.append(item)
                continue

            item = dict(item)
            item["codes_found"] = valid
            if not valid:
                item["has_code"] = False
            cleaned.append(item)

        return cleaned

    # ── Retry-able LLM call ────────────────────────────────────────────────

    def _call_llm_with_retry(
        self,
        user_prompt: str,
        model: str,
        client,
        batch_index: int,
        post_ids: list[str],
        system_prompt: str | None = None,
        attempt: int = 0,
    ) -> str:
        """
        Call the LLM with timeout and retry on transient errors.

        Retries on: timeout, 429, 5xx, and connection errors.
        Does NOT retry on: 400, 401, 403, 404.
        """
        prompt_excerpt = (
            user_prompt[:500] if len(user_prompt) > 500 else user_prompt
        )

        def _record_attempt(success: bool, response_json=None, error_msg: str = ""):
            for pid in post_ids:
                db.upsert_llm_extraction_attempt(
                    post_id=pid,
                    batch_index=batch_index,
                    prompt_excerpt=prompt_excerpt,
                    response_json=response_json[:1000] if response_json and len(response_json) > 1000 else response_json,
                    success=success,
                    error_message=error_msg[:500] if error_msg and len(error_msg) > 500 else error_msg,
                )

        try:
            content = self._call_llm(
                user_prompt,
                model=model,
                client=client,
                system_prompt=system_prompt,
            )
            self._validate_response_contract(content)
            _record_attempt(success=True, response_json=content)
            return content
        except Exception as exc:
            error_msg = str(exc)
            retryable = self._is_retryable(exc)

            if retryable and attempt < config.LLM_RETRY_ATTEMPTS:
                # P1-A: audit F1 — "retry 間隔必須大於 60 秒". Floor the
                # exponential backoff to the configured minimum so a sick
                # endpoint never sees requests faster than once per
                # ``LLM_RETRY_MIN_INTERVAL_SECONDS``. Tests patch the
                # minimum to 0 to keep the suite fast.
                min_interval = float(
                    getattr(config, "LLM_RETRY_MIN_INTERVAL_SECONDS", 60)
                )
                backoff = max(
                    config.LLM_RETRY_BACKOFF_SECONDS * (2 ** attempt),
                    min_interval,
                )
                logger.warning(
                    "LLM call failed (attempt %d/%d, retryable=%s): %s. "
                    "Retrying in %.1fs…",
                    attempt + 1,
                    config.LLM_RETRY_ATTEMPTS + 1,
                    retryable,
                    error_msg,
                    backoff,
                )
                time.sleep(backoff)
                retry_prompt = user_prompt
                if isinstance(exc, ValueError):
                    retry_prompt = (
                        f"{user_prompt}\n\nPrevious response was invalid: {error_msg}. "
                        "Retry and return JSON that matches the required output contract."
                    )
                return self._call_llm_with_retry(
                    retry_prompt,
                    model,
                    client,
                    batch_index,
                    post_ids,
                    system_prompt=system_prompt,
                    attempt=attempt + 1,
                )

            # Exhausted retries or non-retryable — record failure
            logger.error(
                "LLM call failed after %d attempts (non-retryable=%s): %s",
                attempt + 1,
                not retryable,
                error_msg,
            )
            _record_attempt(success=False, error_msg=error_msg)
            raise

    @staticmethod
    def _validate_response_contract(raw: str) -> None:
        """Raise ValueError when the LLM response cannot be parsed as the contract."""
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"LLM response is not valid JSON: {exc}") from exc

        if isinstance(data, dict):
            if "codes" not in data:
                raise ValueError("LLM response JSON object is missing required 'codes' field")
            codes = data["codes"]
        elif isinstance(data, list):
            codes = data
        else:
            raise ValueError(f"LLM response root must be object or list, got {type(data).__name__}")

        if not isinstance(codes, list):
            raise ValueError("LLM response 'codes' field must be a list")

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        """Return True if the exception is a transient error worth retrying.

        P1-A retry whitelist (audit B2 / t_fb869948): only
        timeout / connection / 429 / 5xx are retried. The
        previous implementation also retried ``ValueError``
        schema / prompt contract failures (``invalid JSON``,
        ``missing 'codes'``, ``LLM returned empty content``)
        which let prompt bugs masquerade as transient
        outages and burned the 60s backoff window for no
        benefit. The retry path now only fires on transport
        and 429/5xx failures — schema / prompt contract
        errors propagate immediately so the operator sees
        the real failure and the cycle can fail-closed.

        Note: ``LLM returned empty content`` is intentionally
        not retried in the current policy. If a future
        product decision wants to retry empty content as a
        separate transport hiccup, that branch must be added
        with its own name and its own regression test so it
        does not collide with schema / prompt validation
        failures.
        """
        # Timeout / connection errors — retry
        if isinstance(exc, (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
            TimeoutError,
        )):
            return True
        if isinstance(exc, str):
            # Defensive: callers may pass a string by accident.
            err_str = exc.lower()
        else:
            err_str = str(exc).lower()
        if "timeout" in err_str or "timed out" in err_str:
            return True

        # APIError with status code — classify
        if isinstance(exc, APIError):
            status = getattr(exc, "status_code", None)
            if status is None:
                return False
            # 429 Rate Limit — retry
            if status == 429:
                return True
            # 5xx Server Error — retry
            if 500 <= status < 600:
                return True
            # 400 Bad Request — do not retry
            if status == 400:
                return False
            # 401 / 403 — credentials, do not retry
            if status in (401, 403):
                return False
            return False

        # All other ValueError / generic Exception types are
        # treated as non-retryable. This covers:
        #   * invalid JSON (schema/prompt contract failure)
        #   * missing 'codes' field (schema/prompt contract failure)
        #   * root type not object/list (schema/prompt contract failure)
        #   * 'codes' field not a list (schema/prompt contract failure)
        #   * "LLM returned empty content" (transport-shape hiccup;
        #     see policy note above)
        return False

    def _call_llm(
        self,
        user_prompt: str,
        model: str,
        client=None,
        system_prompt: str | None = None,
    ) -> str:
        """Call the LLM and return raw response content."""
        c = client or self._client
        selected_system_prompt = system_prompt or system_prompt_from_user_prompt(user_prompt)

        kwargs = {
            "model": model,
            "messages": [
                {"role": "system", "content": selected_system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.1,
            "max_tokens": 4096,
        }

        resp = c.chat.completions.create(**kwargs)
        content = resp.choices[0].message.content
        if not content:
            raise ValueError("LLM returned empty content")
        return content

    @staticmethod
    def _parse_response(raw: str) -> list[dict]:
        """Parse the LLM JSON response into normalized code extraction results.

        The prompt asks for {"codes": [...]}, but smaller/local models sometimes
        return a top-level list, or echo post-like objects with `id` + `codes`
        fields. Treat those as recoverable format drift instead of dropping the
        whole live extraction batch.
        """
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            logger.warning("LLM response is not valid JSON: %.200s…", raw)
            raise ValueError(f"LLM response is not valid JSON: {exc}") from exc

        if isinstance(data, dict):
            if "codes" not in data:
                raise ValueError("LLM response JSON object is missing required 'codes' field")
            codes = data["codes"]
        elif isinstance(data, list):
            codes = data
        else:
            logger.warning("LLM response root is not an object or list: %s", type(data))
            raise ValueError(f"LLM response root must be object or list, got {type(data).__name__}")

        if not isinstance(codes, list):
            logger.warning("LLM response 'codes' is not a list: %s", type(codes))
            raise ValueError("LLM response 'codes' field must be a list")

        normalized: list[dict] = []
        for item in codes:
            if not isinstance(item, dict):
                logger.warning("Skipping non-object LLM code item: %r", item)
                continue

            raw_codes = item.get("codes_found", item.get("codes", []))
            if isinstance(raw_codes, (str, dict)):
                raw_codes = [raw_codes]
            elif not isinstance(raw_codes, list):
                raw_codes = []

            scalar_codes: list[str] = []
            for code_item in raw_codes:
                if isinstance(code_item, dict):
                    code_value = str(code_item.get("code", "")).strip()
                    if not code_value:
                        continue
                    normalized.append({
                        "post_id": item.get("post_id") or item.get("id") or code_item.get("post_id") or "",
                        "has_code": True,
                        "codes_found": [code_value],
                        "server": code_item.get("server") or item.get("server", "UNKNOWN"),
                        "reward_description": code_item.get("reward_description") or item.get("reward_description") or item.get("reward") or "",
                        "expiry_hint": code_item.get("expiry_hint") or code_item.get("expiry") or item.get("expiry_hint") or item.get("expiry") or "",
                        "code_in_image": bool(code_item.get("code_in_image", item.get("code_in_image", False))),
                        "confidence": code_item.get("confidence", item.get("confidence")),
                        "source_url": code_item.get("source_url") or item.get("source_url") or item.get("url") or "",
                    })
                else:
                    code_value = str(code_item).strip()
                    if code_value:
                        scalar_codes.append(code_value)

            if scalar_codes or not raw_codes:
                normalized.append({
                    "post_id": item.get("post_id") or item.get("id") or "",
                    "has_code": bool(item.get("has_code", bool(scalar_codes))),
                    "codes_found": scalar_codes,
                    "server": item.get("server", "UNKNOWN"),
                    "reward_description": item.get("reward_description") or item.get("reward") or "",
                    "expiry_hint": item.get("expiry_hint") or item.get("expiry") or "",
                    "code_in_image": bool(item.get("code_in_image", False)),
                    "confidence": item.get("confidence"),
                    "source_url": item.get("source_url") or item.get("url") or "",
                })

        return normalized

    def _extract_codes_from_images(self, posts: list[dict]) -> list[dict]:
        """
        For posts with has_image=True and available media_urls, use the primary
        multimodal model to extract code text from the image.

        Returns:
            List of extraction result dicts.
        """
        results = []

        for post in posts:
            if not post.get("has_image"):
                continue

            media_urls = post.get("media_urls", [])
            if not media_urls:
                continue

            extracted_codes = []
            for image_url in media_urls:
                if not image_url:
                    continue

                try:
                    code_text = self._vision_extract(image_url)
                    if code_text:
                        logger.info(
                            "Multimodal extraction found code from %s: %s",
                            post["id"],
                            code_text[:80],
                        )
                        extracted_codes.append(code_text)
                except Exception as e:
                    logger.warning(
                        "Image extraction failed for %s (post %s): %s",
                        image_url,
                        post["id"],
                        e,
                    )

            results.append({
                "post_id": post["id"],
                "has_code": len(extracted_codes) > 0,
                "codes_found": extracted_codes,
                "server": post.get("server", "UNKNOWN"),
                "reward_description": "",
                "expiry_hint": "",
                "code_in_image": True,
                "confidence": 0.7 if extracted_codes else 0.5,
                "source_url": post.get("url", ""),
            })

        return results

    def _vision_extract(self, image_url: str) -> Optional[str]:
        """
        Download an image and use the primary multimodal model to extract code text.

        Args:
            image_url: URL of the image to analyze.

        Returns:
            Extracted code text, or None if no code found or download not possible.
        """
        if not self._client:
            return None

        # ── URL scheme check — only https allowed (blocks SSRF / local reads) ──
        parsed = urllib.parse.urlparse(image_url)
        if parsed.scheme != "https":
            logger.warning(
                "Rejected non-https image URL (possible SSRF attempt): %s",
                image_url[:100],
            )
            return None

        # ── Download with streaming and size limit ─────────────────────────
        image_data_bytes: bytes = b""
        content_length: int | None = None
        try:
            with requests.get(
                image_url,
                timeout=config.IMAGE_DOWNLOAD_TIMEOUT_SECONDS,
                stream=True,
                headers={"User-Agent": "R1999CodeBot/2.0 (+https://github.com/reverse1999/reverse1999_code_bot)"},
            ) as resp:
                if resp.status_code != 200:
                    logger.warning(
                        "Failed to download image %s: HTTP %d",
                        image_url,
                        resp.status_code,
                    )
                    return None

                content_type = resp.headers.get("Content-Type", "image/jpeg")
                if not content_type.startswith("image/"):
                    logger.warning(
                        "Content-Type for %s is not an image: %s",
                        image_url,
                        content_type,
                    )
                    return None

                content_length_str = resp.headers.get("Content-Length")
                if content_length_str is not None:
                    try:
                        content_length = int(content_length_str)
                    except ValueError:
                        pass

                # Reject by Content-Length header if known and too large
                if content_length is not None and content_length > config.IMAGE_DOWNLOAD_MAX_BYTES:
                    logger.warning(
                        "Image %s Content-Length %d exceeds limit %d — skipping",
                        image_url,
                        content_length,
                        config.IMAGE_DOWNLOAD_MAX_BYTES,
                    )
                    return None

                # Stream and accumulate, enforcing max_bytes as we go
                for chunk in resp.iter_content(chunk_size=65536):
                    image_data_bytes += chunk
                    if len(image_data_bytes) > config.IMAGE_DOWNLOAD_MAX_BYTES:
                        logger.warning(
                            "Image %s exceeded %d bytes during streaming — skipping",
                            image_url,
                            config.IMAGE_DOWNLOAD_MAX_BYTES,
                        )
                        return None

        except requests.exceptions.Timeout:
            logger.warning("Image download timed out for %s", image_url)
            return None
        except requests.exceptions.ConnectionError as e:
            logger.warning("Image download connection error for %s: %s", image_url, e)
            return None
        except Exception as e:
            logger.warning("Failed to download image %s: %s", image_url, e)
            return None

        # Convert to base64 for the OpenAI-compatible multimodal API
        image_data = base64.b64encode(image_data_bytes).decode("utf-8")

        image_prompt = (
            "This is a screenshot or image from a Reverse: 1999 "
            "(重返未來:1999) social media post. Look for any redeem code "
            "(兌換碼/交換コード/gift code) visible in the image. "
            "A redeem code is typically an alphanumeric string, a Japanese "
            "text phrase, or a Chinese text phrase meant for in-game redemption.\n\n"
            "If you see a code, respond with ONLY the code text, nothing else. "
            "If you don't see a code, respond with 'NONE'."
        )

        try:
            response = self._client.chat.completions.create(
                model=config.LLM_PRIMARY_MODEL,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": image_prompt},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:{content_type};base64,{image_data}"
                                },
                            },
                        ],
                    }
                ],
                max_tokens=128,
                temperature=0.1,
            )

            content = response.choices[0].message.content
            if not content or content.strip() == "NONE":
                return None

            return content.strip()
        except Exception as e:
            logger.warning("Image API call failed for %s: %s", image_url, e)
            return None