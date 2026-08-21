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
from collections import Counter
import logging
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
    FANDOM_GL_SYSTEM_PROMPT,
    POCKETTACTICS_GL_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    TWITTER_GL_SYSTEM_PROMPT,
    TWITTER_JP_SYSTEM_PROMPT,
    WIKIRU_JP_SYSTEM_PROMPT,
    build_prompt,
    select_system_prompt,
    system_prompt_from_user_prompt,
)
from llm.batching import make_batches

# Re-export for test compatibility
__all__ = [
    "LLMFineFilter",
    "build_prompt",
    "SYSTEM_PROMPT",
    "TWITTER_GL_SYSTEM_PROMPT",
    "TWITTER_JP_SYSTEM_PROMPT",
    "BAHAMUT_SYSTEM_PROMPT",
    "FACEBOOK_TW_SYSTEM_PROMPT",
    "WIKIRU_JP_SYSTEM_PROMPT",
    "FANDOM_GL_SYSTEM_PROMPT",
    "POCKETTACTICS_GL_SYSTEM_PROMPT",
]  # end of __all__


logger = logging.getLogger(__name__)


# Hard response shape; semantic code decisions remain model-owned.
_CODE_ITEM_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "post_id": {"type": "string"},
        "has_code": {"type": "boolean"},
        "codes_found": {
            "type": "array",
            "items": {"type": "string"},
        },
        "server": {
            "type": "string",
            "enum": ["GL", "JP", "TW", "UNKNOWN"],
        },
        "reward_description": {"type": "string"},
        "expiry_hint": {"type": "string"},
        "code_in_image": {"type": "boolean"},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "source_url": {"type": "string"},
    },
    "required": [
        "post_id",
        "has_code",
        "codes_found",
        "server",
        "reward_description",
        "expiry_hint",
        "code_in_image",
        "confidence",
        "source_url",
    ],
}

RESPONSE_SCHEMA = {
    "name": "redeem_code_extraction",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "codes": {
                "type": "array",
                "items": _CODE_ITEM_SCHEMA,
            }
        },
        "required": ["codes"],
    },
}

def _validate_response_coverage(raw: str, expected_post_ids: list[str]) -> list[dict]:
    """Decode one response and require complete, batch-local post coverage.

    The prompt requires one row for every input post. A syntactically valid
    subset response must not be recorded as a successful attempt because the
    resume layer would then permanently skip the omitted source content.
    Multiple rows for one post are valid when the model assigns different
    servers.
    """
    codes = _decode_response_contract(raw)
    expected = {str(pid) for pid in expected_post_ids}
    actual = {str(item["post_id"]) for item in codes}
    if not expected:
        raise ValueError("LLM batch must contain at least one input post")
    if not codes:
        raise ValueError("LLM response must contain one row per input post")
    missing = sorted(expected - actual)
    foreign = sorted(actual - expected)
    if missing or foreign:
        details = []
        if missing:
            details.append("missing=" + ",".join(missing))
        if foreign:
            details.append("foreign=" + ",".join(foreign))
        raise ValueError("LLM response post_id coverage mismatch: " + " ".join(details))
    return codes


def _decode_response_contract(raw: str) -> list[dict]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"LLM response is not valid JSON: {exc}") from exc
    if not isinstance(data, dict) or set(data) != {"codes"}:
        raise ValueError("LLM response root must contain only the 'codes' field")
    codes = data["codes"]
    if not isinstance(codes, list):
        raise ValueError("LLM response 'codes' field must be a list")

    required = set(_CODE_ITEM_SCHEMA["required"])
    for index, item in enumerate(codes):
        if not isinstance(item, dict) or set(item) != required:
            raise ValueError(f"LLM code item {index} does not match the required fields")
        for field in (
            "post_id",
            "server",
            "reward_description",
            "expiry_hint",
            "source_url",
        ):
            if not isinstance(item[field], str):
                raise ValueError(f"LLM code item {index} field {field} must be a string")
        if type(item["has_code"]) is not bool or type(item["code_in_image"]) is not bool:
            raise ValueError(f"LLM code item {index} boolean fields are invalid")
        if (
            not isinstance(item["codes_found"], list)
            or not all(isinstance(code, str) for code in item["codes_found"])
        ):
            raise ValueError(f"LLM code item {index} codes_found must be a string list")
        if item["server"] not in {"GL", "JP", "TW", "UNKNOWN"}:
            raise ValueError(f"LLM code item {index} server is invalid")
        confidence = item["confidence"]
        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not 0 <= confidence <= 1
        ):
            raise ValueError(f"LLM code item {index} confidence is invalid")
        if item["has_code"] != bool(item["codes_found"]):
            raise ValueError(f"LLM code item {index} has_code contradicts codes_found")
    return codes


class LLMFineFilter:
    """LLM-powered fine filter for code extraction."""

    def __init__(self):
        self._client = None
        self._fallback_client = None
        self._init_clients()
        # Learned per client/model so one unsupported response_format does not
        # cause another failed probe for every source batch in this process.
        self._response_format_modes: dict[tuple[int, str], str] = {}
        # Per-call failure tracking. Reset on every extract_codes() entry so
        # callers can read these after a call to know whether the LLM step
        # completed cleanly. Used by main.run_cycle() to fail-closed when the
        # LLM step lost batches (task t_f8b16b11 Blocker 1 / F2).
        self.last_extraction_failures: list[dict] = []
        self.last_batches_attempted: int = 0
        self.last_batches_succeeded: int = 0
        self.last_llm_input_posts: int = 0
        self.last_llm_result_rows: int = 0
        self.completed_post_ids: set[str] = set()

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

    def probe_response_format_capabilities(self) -> dict[str, str]:
        """Probe configured primary and fallback models once at process startup.

        Results are intentionally process-local: provider capabilities can
        change between restarts, while the configured clients/models remain
        fixed during one bot process. A failed/auth/transient probe stays
        ``unknown`` so the first real request can use the normal adaptive path.
        """
        results: dict[str, str] = {}
        endpoints = (
            ("primary", self._client, config.LLM_PRIMARY_MODEL,
             config.LLM_PRIMARY_BASE_URL),
            ("fallback", self._fallback_client, config.LLM_FALLBACK_MODEL,
             config.LLM_FALLBACK_BASE_URL),
        )
        probe_schema = {
            "name": "response_format_capability_probe",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"ok": {"type": "boolean"}},
                "required": ["ok"],
            },
        }
        messages = [
            {"role": "system", "content": "Return JSON only."},
            {"role": "user", "content": 'Return {"ok":true}.'},
        ]

        for label, client, model, base_url in endpoints:
            if client is None or not model:
                results[label] = "unconfigured"
                logger.info(
                    "LLM response-format probe: endpoint=%s unconfigured", label
                )
                continue

            key = (id(client), model)
            kwargs = {
                "model": model,
                "messages": messages,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": probe_schema,
                },
                "temperature": 0,
                "max_tokens": 16,
                "timeout": min(float(config.LLM_TIMEOUT_SECONDS), 30.0),
            }
            if ":free" in model or "openrouter.ai" in str(base_url).lower():
                kwargs["extra_body"] = {
                    "reasoning": {"enabled": False, "exclude": True},
                    "provider": {"require_parameters": True},
                }

            try:
                client.chat.completions.create(**kwargs)
                mode = "json_schema"
            except APIError as exc:
                message = str(exc).lower()
                status = getattr(exc, "status_code", None)
                unsupported_schema = (
                    status == 400
                    and any(term in message for term in (
                        "json_schema", "response_format", "schema"
                    ))
                )
                no_capable_endpoint = (
                    status == 404
                    and any(term in message for term in (
                        "requested parameters", "no endpoints"
                    ))
                )
                if no_capable_endpoint:
                    mode = "plain"
                elif unsupported_schema:
                    kwargs["response_format"] = {"type": "json_object"}
                    try:
                        client.chat.completions.create(**kwargs)
                        mode = "json_object"
                    except APIError:
                        mode = "plain"
                else:
                    results[label] = "unknown"
                    logger.warning(
                        "LLM response-format probe unresolved: endpoint=%s "
                        "model=%s error=%s: %s",
                        label, model, type(exc).__name__, exc,
                    )
                    continue
            except Exception as exc:
                results[label] = "unknown"
                logger.warning(
                    "LLM response-format probe unresolved: endpoint=%s "
                    "model=%s error=%s: %s",
                    label, model, type(exc).__name__, exc,
                )
                continue

            self._response_format_modes[key] = mode
            results[label] = mode
            logger.info(
                "LLM response-format probe: endpoint=%s model=%s mode=%s",
                label, model, mode,
            )

        return results

    def extract_codes(self, posts: list[dict]) -> list[dict]:
        """
        Extract redemption codes from candidate posts.

        Every input post is sent directly to its source-specific LLM prompt.

        Posts are batched per source. A source batch is split only when it
        reaches the configured token or post-count limit; oversized individual
        oversized posts are split into lossless overlapping chunks, and each
        resulting request is retried independently.

        For posts flagged as code_in_image or has_image=True, also runs
        multimodal extraction on any associated images to recover code text.

        Args:
            posts: List of post dicts (passed through coarse filter).

        Returns:
            List of extraction result dicts (schema matches
            the 'codes' array from the LLM output).
        """
        # Reset per-call state.
        self.last_extraction_failures = []
        self.last_batches_attempted = 0
        self.last_batches_succeeded = 0
        self.last_llm_input_posts = len(posts)
        self.last_llm_result_rows = 0
        self.completed_post_ids = set()

        remaining_posts = list(posts)
        if not remaining_posts:
            self._batches_count = 0
            return []

        if not self._client:
            logger.info(
                "LLMFineFilter stub: returning empty results "
                "(primary LLM not configured)."
            )
            self.last_extraction_failures = [{
                "batch_index": 0,
                "post_ids": [str(p.get("id", "")) for p in remaining_posts],
                "primary_error": "primary LLM client not configured",
                "fallback_error": None,
            }]
            self._batches_count = 0
            return []

        all_results: list[dict] = []

        grouped_posts: dict[tuple[str, str, str], list[dict]] = {}
        for post in remaining_posts:
            system_prompt = select_system_prompt([post])
            source_key = (
                system_prompt,
                str(post.get("platform", "")).lower(),
                str(post.get("account", "")).casefold(),
            )
            grouped_posts.setdefault(source_key, []).append(post)

        batches_with_prompts: list[tuple[list[dict], str]] = []
        for source_key, group in grouped_posts.items():
            system_prompt = source_key[0]
            for batch in make_batches(group, system_prompt=system_prompt):
                batches_with_prompts.append((batch, system_prompt))

        self._batches_count = len(batches_with_prompts)
        batch_index = 0
        expected_chunk_counts = Counter(
            str(post["id"])
            for batch, _prompt in batches_with_prompts
            for post in batch
        )
        successful_chunk_counts: Counter[str] = Counter()

        for batch, system_prompt in batches_with_prompts:
            post_ids = [post["id"] for post in batch]
            user_prompt = build_prompt(batch)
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
                results = _validate_response_coverage(response, post_ids)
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
                        results = _validate_response_coverage(response, post_ids)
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
                for pid in post_ids:
                    successful_chunk_counts[str(pid)] += 1
            all_results.extend(results)

        self.completed_post_ids = {
            pid for pid, expected_count in expected_chunk_counts.items()
            if successful_chunk_counts[pid] == expected_count
        }

        # ── Step 2: Multimodal extraction for image posts ─────────────────
        vision_results = self._extract_codes_from_images(posts)

        # Merge: image results supplement existing results.
        # Image results take priority for code_in_image fields.
        for vision_item in vision_results:
            matched = False
            for existing in all_results:
                if existing["post_id"] == vision_item["post_id"]:
                    merged_codes: list[str] = []
                    for code in [*existing.get("codes_found", []), *vision_item.get("codes_found", [])]:
                        if code not in merged_codes:
                            merged_codes.append(code)
                    existing["codes_found"] = merged_codes
                    existing["has_code"] = bool(merged_codes)
                    existing["code_in_image"] = bool(
                        existing.get("code_in_image") or vision_item.get("code_in_image")
                    )
                    existing["confidence"] = max(
                        existing.get("confidence", 0) or 0,
                        vision_item.get("confidence", 0) or 0,
                    )
                    if not existing.get("source_url"):
                        existing["source_url"] = vision_item.get("source_url", "")
                    matched = True
                    break
            if not matched:
                all_results.append(vision_item)

        self.last_llm_result_rows = len(all_results)

        return all_results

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
            _validate_response_coverage(content, post_ids)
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
        _decode_response_contract(raw)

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
        """Call the LLM with a hard JSON schema when the endpoint supports it."""
        c = client or self._client
        selected_system_prompt = (
            system_prompt or system_prompt_from_user_prompt(user_prompt)
        )
        if c is self._fallback_client:
            endpoint_url = str(config.LLM_FALLBACK_BASE_URL).lower()
        elif c is self._client:
            endpoint_url = str(config.LLM_PRIMARY_BASE_URL).lower()
        else:
            # Direct unit/integration callers pass an explicit client without
            # assigning it to the instance. Preserve provider detection there.
            endpoint_url = " ".join((
                str(config.LLM_PRIMARY_BASE_URL).lower(),
                str(config.LLM_FALLBACK_BASE_URL).lower(),
            ))
        is_openrouter = "openrouter.ai" in endpoint_url
        capability_key = (id(c), model)
        mode = self._response_format_modes.get(capability_key)
        if mode is None:
            mode = "json_schema"
            self._response_format_modes[capability_key] = mode

        kwargs = {
            "model": model,
            "messages": [
                {"role": "system", "content": selected_system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.1,
            "max_tokens": config.LLM_MAX_OUTPUT_TOKENS,
        }
        if mode == "json_schema":
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": RESPONSE_SCHEMA,
            }
        elif mode == "json_object":
            kwargs["response_format"] = {"type": "json_object"}

        if ":free" in model or is_openrouter:
            kwargs["extra_body"] = {
                "reasoning": {"enabled": False, "exclude": True},
                "provider": {"require_parameters": True},
            }

        try:
            resp = c.chat.completions.create(**kwargs)
        except APIError as exc:
            message = str(exc).lower()
            status = getattr(exc, "status_code", None)
            unsupported_schema = (
                status == 400
                and any(term in message for term in ("json_schema", "response_format", "schema"))
            )
            no_capable_endpoint = (
                status == 404
                and any(term in message for term in ("requested parameters", "no endpoints"))
            )
            if not unsupported_schema and not no_capable_endpoint:
                raise
            if no_capable_endpoint or mode == "json_object":
                next_mode = "plain"
                logger.warning(
                    "Model %s does not support response_format; using prompt JSON "
                    "with local contract validation for subsequent calls",
                    model,
                )
            else:
                next_mode = "json_object"
                logger.warning(
                    "LLM endpoint does not support strict json_schema; using "
                    "json_object for subsequent calls with local validation"
                )
            self._response_format_modes[capability_key] = next_mode
            if next_mode == "plain":
                kwargs.pop("response_format", None)
            else:
                kwargs["response_format"] = {"type": "json_object"}
            resp = c.chat.completions.create(**kwargs)

        choices = getattr(resp, "choices", None)
        message = getattr(choices[0], "message", None) if choices else None
        content = getattr(message, "content", None)
        if not content:
            raise ValueError("LLM returned empty content")
        return content

    @staticmethod
    def _parse_response(raw: str) -> list[dict]:
        """Return schema-valid model rows without semantic rewriting."""
        return _decode_response_contract(raw)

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