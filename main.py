"""
R1999 Code Bot v2 — Main entry point and orchestration loop.

Active 4-source architecture:
  - JP: Wikiru JP + Bahamut
  - GL: Reddit GL RSS + Bahamut
  - TW: Facebook FetchRSS + Bahamut

Cycle flow (every CYCLE_INTERVAL_HOURS hours):
  Step 0: Resume incomplete extractions (coarse filter -> LLM -> persist)
  Step 1–2: Collect from Facebook, Bahamut, Wikiru, Reddit
  Step 3–5: Ingest new posts -> coarse filter -> LLM extract -> persist
  Step 6: Mark expired codes
  Step 7: Single unified publish pass (backlog + fresh codes together)
  Step 8: Per-source independent checkpoint updates
  Step 9–10: Finalize pipeline_runs & raw data retention cleanup
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime, timedelta

import schedule

import config
from collectors.bahamut_collector import BahamutCollector
from collectors.facebook_collector import FacebookCollector
from collectors.reddit_collector import RedditCollector
from collectors.wikiru_collector import WikiruCollector
from filters.coarse_filter import coarse_filter
from llm.fine_filter import LLMFineFilter
from main_policy import (
    SOURCE_NAME_BAHAMUT,
    SOURCE_NAME_FACEBOOK,
    SOURCE_NAME_REDDIT,
    SOURCE_NAME_WIKIRU,
    TAG_SERVER_HEALTH_FAIL,
    compute_source_unavailable_tags,
    decide_checkpoint_actions,
    has_server_health_fail,
    should_pipeline_status_fail,
)
from pipeline.extraction_persistence import (
    build_post_context_lookup,  # noqa: F401
    persist_extractions,
)
from pipeline.publishing import build_publish_plan
from publisher.bluesky_bot import BlueskyPublisher
from startup_identity import emit_startup_identity_once
from storage import checkpoints, db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger("main")


# ── Observability & failure helpers ──────────────────────────────────────────


def _format_llm_batch_failure_error(
    current_error_msg: str | None,
    failures: list[dict],
    attempted: int,
    *,
    prefix: str,
    logger: logging.Logger,
    metrics: dict,
    source: str,
) -> str:
    """Build a deterministic error string and update failure metrics."""
    if not failures:
        return current_error_msg or ""
    sample = failures[0]
    err_str = (
        f"{prefix}:{len(failures)}/{attempted} batches; "
        f"primary={sample.get('primary_error')!s}; "
        f"fallback={sample.get('fallback_error')!s}; "
        f"first_batch_post_ids={sample.get('post_ids')}"
    )
    new_err = err_str if current_error_msg is None else f"{current_error_msg}; {err_str}"
    metrics["llm_batches_failed"] = metrics.get("llm_batches_failed", 0) + len(failures)
    metrics["llm_batches_attempted"] = metrics.get("llm_batches_attempted", 0) + attempted
    logger.error(
        "%s LLM batch failures: %d/%d batches lost; cycle will fail-closed. First failure: %s",
        source, len(failures), attempted, err_str,
    )
    return new_err


def _update_llm_fail_streak(attempted: int, succeeded: int) -> tuple[int, bool]:
    """Track consecutive all-LLM-fail cycles in ``app_settings``."""
    threshold = int(getattr(config, "LLM_FAIL_ALARM_THRESHOLD", 3))
    try:
        current = int(db.get_setting("llm_fail_streak", "0") or "0")
    except (TypeError, ValueError):
        current = 0
    if attempted <= 0:
        return current, False
    if succeeded > 0:
        db.set_setting("llm_fail_streak", "0")
        db.set_setting("llm_fail_alarm_v1", "0")
        return 0, False
    new_streak = current + 1
    db.set_setting("llm_fail_streak", str(new_streak))
    if new_streak < threshold:
        return new_streak, False
    if db.get_setting("llm_fail_alarm_v1", "0") == "1":
        return new_streak, False
    db.set_setting("llm_fail_alarm_v1", "1")
    return new_streak, True


def _log_publishable_queue_breakdown(
    unpublished: list[dict],
    logger: logging.Logger,
) -> None:
    """Log why the publish queue is empty over the last 30 days."""
    try:
        conn = db.get_connection()
        cutoff = (datetime.now(UTC).replace(tzinfo=None) - timedelta(days=30)).isoformat()
        rows = conn.execute(
            """
            SELECT id, code, server, published, expiry_parsed, publish_state
            FROM extracted_codes
            WHERE extracted_at >= ?
            """,
            (cutoff,),
        ).fetchall()
        conn.close()

        total = len(rows)
        now_utc = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
        expired = sum(
            1 for r in rows
            if r["published"] == -1
            or (
                r["published"] == 0
                and r["expiry_parsed"]
                and str(r["expiry_parsed"]).replace("T", " ")[:19] <= now_utc
            )
        )
        suppressed = sum(
            1 for r in rows
            if r["published"] == 0
            and r["publish_state"]
            and str(r["publish_state"]) != "new"
        )
        already_published = sum(1 for r in rows if r["published"] == 1)
        logger.info(
            "No unpublished codes to publish. "
            "Queue breakdown (last 30d): publishable=%d, expired=%d, "
            "suppressed=%d, already_published=%d, total=%d",
            len(unpublished), expired, suppressed, already_published, total,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Queue breakdown logging failed: %s", exc)


def _summarize_bahamut_checkpoint(update: dict) -> str:
    """Return a bounded Bahamut checkpoint summary for logs."""
    has_semantic_sha = bool(update.get("last_seen_code_payload_sha256"))
    semantic_sha = str(
        update.get("last_seen_code_payload_sha256")
        or update.get("last_seen_text_sha256")
        or "unknown"
    )[:12]
    sha_label = "semantic_sha" if has_semantic_sha else "sha"
    transport = str(update.get("last_completed_transport") or update.get("transport") or "unknown")
    baseline = update.get("baseline_identity")
    raw_rows = baseline.get("rows", []) if isinstance(baseline, dict) else []
    rows = raw_rows if isinstance(raw_rows, list) else []
    counts = {"TW": 0, "JP": 0, "GL": 0}
    for row in rows:
        if isinstance(row, dict):
            srv = str(row.get("server") or "").upper()
            if srv in counts:
                counts[srv] += 1
    server_dates = update.get("server_update_dates")
    date_parts = (
        [f"{s}:{str(server_dates.get(s) or 'unknown')[:16]}" for s in ("TW", "JP", "GL")]
        if isinstance(server_dates, dict)
        else []
    )
    dates_summary = ",".join(date_parts) if date_parts else "unknown"
    fetched_at = str(update.get("fetched_at") or "unknown")[:40]
    http_status = str(update.get("http_status") or "unknown")[:12]
    return (
        f"transport={transport} {sha_label}={semantic_sha} baseline_rows={len(rows)} "
        f"(TW={counts['TW']} JP={counts['JP']} GL={counts['GL']}) "
        f"server_dates={dates_summary} http_status={http_status} fetched_at={fetched_at}"
    )


def _build_bounded_raw_json(post: dict) -> str | None:
    """Serialize bounded raw-payload diagnostic fields for ``raw_posts.raw_json``."""
    sha = post.get("raw_payload_sha256")
    kind = post.get("raw_source_kind")
    excerpt = post.get("raw_payload_excerpt")
    if sha is None and kind is None and excerpt is None:
        return None
    bounded: dict = {
        "source_kind": kind,
        "sha256": sha,
        "excerpt": excerpt,
    }
    if excerpt is not None:
        bounded["excerpt_bytes"] = len(excerpt.encode("utf-8"))
    return json.dumps(bounded, ensure_ascii=False)


# ── Main orchestrator ────────────────────────────────────────────────────────


class CodeBot:
    """Orchestrate the 4-source collection -> extraction -> unified publish pipeline."""

    def __init__(self):
        db.init_db()
        logger.info("Database initialised at %s", config.DB_PATH)

        self.facebook_collector = FacebookCollector()
        self.bahamut_collector = BahamutCollector()
        self.wikiru_collector = WikiruCollector()
        self.reddit_collector = RedditCollector()
        self.llm_filter = LLMFineFilter()
        self.publisher = BlueskyPublisher()

        self._run_id: int | None = None
        self._facebook_ok: bool = False
        self._bahamut_ok: bool = False
        self._bahamut_error: str | None = None
        self._wikiru_ok: bool = False
        self._reddit_ok: bool = False
        self._source_unavailable: list[str] = []

    def run_cycle(self) -> bool:
        """Execute one full collection -> extraction -> expire -> publish cycle.

        Returns ``True`` when the cycle finishes with no recorded errors,
        ``False`` otherwise.
        """
        run_id = db.start_pipeline_run()
        self._run_id = run_id
        logger.info("=== Starting cycle (run_id=%d) ===", run_id)

        metrics = {
            "posts_collected": 0,
            "posts_new": 0,
            "posts_coarse_passed": 0,
            "llm_batches": 0,
            "codes_inserted": 0,
            "published_count": 0,
            "published_batches": 0,
            "published_skipped": 0,
        }
        error_msg: str | None = None
        cycle_interrupted = False
        self._source_unavailable = []
        cycle_llm_attempted = 0
        cycle_llm_succeeded = 0

        # Pre-load all 4 source checkpoints before resume so cold-start baseline
        # suppression stays sticky across both resume and fresh extraction.
        facebook_checkpoint = checkpoints.load_facebook()
        bahamut_checkpoint = checkpoints.load_bahamut()
        wikiru_checkpoint = checkpoints.load_wikiru()
        reddit_checkpoint = checkpoints.load_reddit()

        cold_start_flags = {
            "facebook": facebook_checkpoint is None,
            "bahamut": bahamut_checkpoint is None,
            "wikiru_jp": wikiru_checkpoint is None,
            "reddit_gl": reddit_checkpoint is None,
        }

        try:
            # ── Step 0: Resume incomplete extractions (NO publishing here) ────
            resume_failures = self._recover_incomplete_extractions(
                metrics,
                cold_start_flags=cold_start_flags,
            )
            resume_attempted = getattr(self.llm_filter, "last_batches_attempted", 0) or 0
            resume_succeeded = getattr(self.llm_filter, "last_batches_succeeded", 0) or 0
            cycle_llm_attempted += resume_attempted
            cycle_llm_succeeded += resume_succeeded
            metrics["llm_batches_succeeded"] = (
                metrics.get("llm_batches_succeeded", 0) + resume_succeeded
            )
            if resume_failures:
                error_msg = _format_llm_batch_failure_error(
                    error_msg, resume_failures, resume_attempted,
                    prefix="llm_extraction_failed(resume)",
                    logger=logger,
                    metrics=metrics,
                    source="Resume",
                )
            else:
                metrics["llm_batches_attempted"] = (
                    metrics.get("llm_batches_attempted", 0) + resume_attempted
                )

            # ── Step 1–2: Collect from all 4 active sources ───────────────────
            facebook_posts, facebook_update = self._collect_facebook(facebook_checkpoint)
            bahamut_posts, bahamut_update = self._collect_bahamut(bahamut_checkpoint)
            wikiru_posts, wikiru_update = self._collect_wikiru(wikiru_checkpoint)
            reddit_posts, reddit_update = self._collect_reddit(reddit_checkpoint)

            all_posts = facebook_posts + bahamut_posts + wikiru_posts + reddit_posts
            metrics["posts_collected"] = len(all_posts)
            logger.info(
                "Collected %d posts (Facebook: %d, Bahamut: %d, Wikiru: %d, Reddit: %d)",
                len(all_posts),
                len(facebook_posts),
                len(bahamut_posts),
                len(wikiru_posts),
                len(reddit_posts),
            )

            # ── Step 3: Persist raw posts (new rows only) ─────────────────────
            posts_to_filter: list[dict] = []
            for post in all_posts:
                baseline_reason = _baseline_reason_for_platform(
                    post.get("platform", ""),
                    cold_start_flags,
                )
                # Explicit 3-state persistence on raw_posts.baseline_suppressed_reason:
                #   non-empty str -> cold-start baseline post
                #   ""            -> explicitly classified non-baseline post
                #   NULL          -> legacy pre-migration / unclassified row
                persisted_baseline_marker = (
                    baseline_reason if baseline_reason is not None else ""
                )
                result = db.upsert_raw_post(
                    post_id=post["id"],
                    server=post["server"],
                    account=post["account"],
                    platform=post["platform"],
                    text=post["text"],
                    created_at=post["created_at"],
                    is_retweet=post.get("is_retweet", False),
                    has_image=post.get("has_image", False),
                    url=post.get("url"),
                    raw_json=_build_bounded_raw_json(post),
                    baseline_suppressed_reason=persisted_baseline_marker,
                    ingested_run_id=run_id,
                )
                if result.get("inserted"):
                    post_copy = dict(post)
                    post_copy["baseline_suppressed_reason"] = persisted_baseline_marker
                    post_copy["ingested_run_id"] = run_id
                    posts_to_filter.append(post_copy)
            metrics["posts_new"] = len(posts_to_filter)

            # ── Step 4–5: Coarse filter -> LLM extraction -> persist ──────────
            if posts_to_filter:
                candidates: list[dict] = []
                for post in posts_to_filter:
                    cf = coarse_filter(
                        text=post["text"],
                        is_retweet=post.get("is_retweet", False),
                        has_image=post.get("has_image", False),
                        platform=post.get("platform", ""),
                    )
                    db.upsert_coarse_filter_result(
                        post_id=post["id"],
                        score=cf["score"],
                        signals=cf["matched_signals"],
                        passed=cf["passed"],
                    )
                    if cf["verdict"] == "passed":
                        candidates.append(post)

                metrics["posts_coarse_passed"] += len(candidates)
                logger.info(
                    "Coarse filter: %d passed, %d held/discarded",
                    len(candidates),
                    len(posts_to_filter) - len(candidates),
                )

                if candidates:
                    extracted = self.llm_filter.extract_codes(candidates)
                    metrics["llm_batches"] += getattr(self.llm_filter, "_batches_count", 0)
                    failed = getattr(self.llm_filter, "last_extraction_failures", []) or []
                    attempted = getattr(self.llm_filter, "last_batches_attempted", 0) or 0
                    succeeded = getattr(self.llm_filter, "last_batches_succeeded", 0) or 0
                    cycle_llm_attempted += attempted
                    cycle_llm_succeeded += succeeded
                    metrics["llm_input_posts"] = int(
                        getattr(self.llm_filter, "last_llm_input_posts", len(candidates)) or 0
                    )
                    metrics["llm_rows"] = int(
                        getattr(self.llm_filter, "last_llm_result_rows", len(extracted)) or 0
                    )
                    logger.info(
                        "Step 5 LLM extraction: rows=%d for %d input posts "
                        "(batches: %d/%d succeeded, %d failed)",
                        metrics["llm_rows"],
                        metrics["llm_input_posts"],
                        succeeded,
                        attempted,
                        len(failed),
                    )
                    if failed:
                        error_msg = _format_llm_batch_failure_error(
                            error_msg, failed, attempted,
                            prefix="llm_extraction_failed",
                            logger=logger,
                            metrics=metrics,
                            source="Step 5",
                        )

                    cold_start_suppression = _build_cold_start_suppression(
                        candidates, cold_start_flags
                    )
                    if cold_start_suppression:
                        logger.info(
                            "Cold-start baseline suppression active for %d post(s): %s",
                            len(cold_start_suppression),
                            sorted(set(cold_start_suppression.values())),
                        )

                    persist_result = persist_extractions(
                        extracted,
                        fallback_raw_posts=list(all_posts),
                        cold_start_suppression=cold_start_suppression,
                        resume=False,
                    )
                    metrics["codes_inserted"] += persist_result.inserted
                    db.mark_llm_post_completions(
                        getattr(self.llm_filter, "completed_post_ids", set())
                    )

            # ── Step 6: Expire past codes ─────────────────────────────────────
            db.mark_expired_codes()

            # ── Step 7: Unified single-pass publish (backlog + fresh) ─────────
            self._publish_pending_codes(metrics)

            # ── Step 8: Per-source independent checkpoint updates ─────────────
            self._update_checkpoints(
                facebook_update,
                bahamut_update,
                wikiru_update=wikiru_update,
                reddit_update=reddit_update,
            )

            if not all_posts:
                if self._source_unavailable:
                    logger.info(
                        "No posts collected; source degradation=%s",
                        ",".join(dict.fromkeys(self._source_unavailable)),
                    )
                else:
                    logger.info("No new posts; cycle complete.")

        except Exception as exc:
            error_msg = f"{type(exc).__name__}: {exc}"
            logger.exception("Cycle failed")

        except BaseException as exc:
            cycle_interrupted = True
            detail = str(exc)
            error_msg = type(exc).__name__ + (f": {detail}" if detail else "")
            logger.warning("Cycle interrupted by %s", type(exc).__name__)
            raise

        finally:
            unique_sources = list(dict.fromkeys(self._source_unavailable))
            server_health_fail = has_server_health_fail(unique_sources)
            for tag in unique_sources:
                if not error_msg or tag not in error_msg:
                    error_msg = (error_msg + "; " if error_msg else "") + tag
            if server_health_fail and (not error_msg or TAG_SERVER_HEALTH_FAIL not in error_msg):
                error_msg = (error_msg + "; " if error_msg else "") + TAG_SERVER_HEALTH_FAIL

            try:
                llm_streak, llm_should_alarm = _update_llm_fail_streak(
                    cycle_llm_attempted, cycle_llm_succeeded
                )
            except Exception as streak_exc:  # noqa: BLE001
                logger.warning("LLM fail streak update failed (non-fatal): %s", streak_exc)
                llm_streak, llm_should_alarm = 0, False

            if llm_should_alarm:
                logger.error(
                    "LLM alarm: failed for %d consecutive cycles (threshold=%d)",
                    llm_streak, getattr(config, "LLM_FAIL_ALARM_THRESHOLD", 3),
                )
                if not error_msg or f"llm_fail_count={llm_streak}" not in error_msg:
                    error_msg = (error_msg + "; " if error_msg else "") + f"llm_fail_count={llm_streak}"

            llm_extraction_failed = bool(error_msg) and ("llm_extraction_failed" in error_msg)
            pipeline_failed = cycle_interrupted or should_pipeline_status_fail(
                server_health_fail, llm_should_alarm, llm_extraction_failed,
            )
            db.finish_pipeline_run(
                run_id,
                "failed" if pipeline_failed else "done",
                metrics,
                error_msg,
                source_unavailable=",".join(unique_sources) if unique_sources else None,
            )
            try:
                cleanup_stats = db.cleanup_raw_data()
                if cleanup_stats["raw_json_cleared"] or cleanup_stats["llm_attempts_cleared"]:
                    logger.info(
                        "Cleanup: raw_json cleared=%d, llm_attempts cleared=%d",
                        cleanup_stats["raw_json_cleared"],
                        cleanup_stats["llm_attempts_cleared"],
                    )
            except Exception as cleanup_exc:  # noqa: BLE001
                logger.warning("cleanup_raw_data() failed (non-fatal): %s", cleanup_exc)
            logger.info("=== Cycle complete (run_id=%d, error=%s) ===", run_id, error_msg)

        return error_msg is None

    # ── Step 7 unified publisher ──────────────────────────────────────────────

    def _publish_pending_codes(self, metrics: dict) -> None:
        """Plan and publish pending eligible codes once per cycle."""
        unpublished = db.get_unpublished_codes()
        if not unpublished:
            _log_publishable_queue_breakdown(unpublished, logger)
            return

        max_batches = max(1, int(getattr(config, "PUBLISH_MAX_BATCHES_PER_CYCLE", 1)))
        plan = build_publish_plan(unpublished, max_batches=max_batches)
        metrics["published_skipped"] = len(plan.skipped)

        if plan.skipped:
            reason_breakdown: dict[str, int] = {}
            for entry in plan.skipped:
                reason = entry.get("reason", "unknown")
                reason_breakdown[reason] = reason_breakdown.get(reason, 0) + 1
            logger.warning(
                "Publish planner skipped/deferred %d code(s): %s",
                len(plan.skipped),
                reason_breakdown,
            )

        if not plan.batches:
            logger.info("Publish planner produced 0 publishable batches this cycle.")
            return

        published_batches = self.publisher.publish_batch(plan.batches)
        planned_codes = sum(len(ids) for ids, _ in plan.batches)
        metrics["published_batches"] = published_batches
        metrics["published_count"] = published_batches

        mode_label = "dry-run" if config.PUBLISH_DRY_RUN else "live"
        logger.info(
            "Publish (%s): %d/%d batch(es) completed (planned_codes=%d, servers=%s, deferred=%d)",
            mode_label,
            published_batches,
            len(plan.batches),
            planned_codes,
            list(plan.kept_servers),
            len(plan.deferred_ids),
        )

    # ── Step 0 extraction resume ──────────────────────────────────────────────

    def _recover_incomplete_extractions(
        self,
        metrics: dict,
        *,
        cold_start_flags: dict[str, bool] | None = None,
    ) -> list[dict]:
        """Recover raw posts stuck before coarse filter or LLM completion.

        Publishing is intentionally NOT performed here — Step 7 handles all
        unpublished codes (resume + fresh) in one unified pass.
        """
        flags = cold_start_flags or {}
        recovery_failures: list[dict] = []
        self.llm_filter.last_extraction_failures = []
        self.llm_filter.last_batches_attempted = 0
        self.llm_filter.last_batches_succeeded = 0

        # Layer 1: raw_posts without coarse_filter_results
        unprocessed = db.get_unprocessed_raw_posts(limit=200)
        if unprocessed:
            logger.info("Resume: recovering %d raw_posts without coarse filter", len(unprocessed))
            for post in unprocessed:
                cf = coarse_filter(
                    text=post["text"],
                    is_retweet=bool(post.get("is_retweet")),
                    has_image=bool(post.get("has_image")),
                    platform=post.get("platform", ""),
                )
                db.upsert_coarse_filter_result(
                    post_id=post["id"],
                    score=cf["score"],
                    signals=cf["matched_signals"],
                    passed=cf["passed"],
                )
                if cf["verdict"] == "passed":
                    metrics["posts_coarse_passed"] = metrics.get("posts_coarse_passed", 0) + 1

        # Layer 2: coarse-passed posts without durable llm_post_completions
        needing_llm = db.get_coarse_passed_unprocessed(limit=200)
        if needing_llm:
            logger.info("Resume: sending %d unprocessed post(s) to LLM", len(needing_llm))
            extracted = self.llm_filter.extract_codes(list(needing_llm))
            metrics["llm_batches"] = metrics.get("llm_batches", 0) + getattr(
                self.llm_filter, "_batches_count", 0
            )
            failed = getattr(self.llm_filter, "last_extraction_failures", []) or []
            attempted = getattr(self.llm_filter, "last_batches_attempted", 0) or 0
            succeeded = getattr(self.llm_filter, "last_batches_succeeded", 0) or 0
            recovery_failures = list(failed)
            metrics["resume_llm_input_posts"] = int(
                getattr(self.llm_filter, "last_llm_input_posts", len(needing_llm)) or 0
            )
            metrics["resume_llm_rows"] = int(
                getattr(self.llm_filter, "last_llm_result_rows", len(extracted)) or 0
            )
            logger.info(
                "Resume LLM extraction: rows=%d for %d input posts (batches: %d/%d succeeded, %d failed)",
                metrics["resume_llm_rows"],
                metrics["resume_llm_input_posts"],
                succeeded,
                attempted,
                len(failed),
            )
            if failed:
                logger.warning(
                    "Resume LLM batch failures: %d/%d",
                    len(failed),
                    attempted,
                )

            resume_cold_start = _build_cold_start_suppression(
                needing_llm,
                flags,
            )
            resume_result = persist_extractions(
                extracted,
                fallback_raw_posts=list(needing_llm),
                cold_start_suppression=resume_cold_start,
                resume=True,
            )
            metrics["codes_inserted"] = metrics.get("codes_inserted", 0) + resume_result.inserted
            db.mark_llm_post_completions(
                getattr(self.llm_filter, "completed_post_ids", set())
            )

        return recovery_failures

    # ── Step 8 checkpoint updates ─────────────────────────────────────────────

    def _update_checkpoints(
        self,
        facebook_update: dict | None,
        bahamut_update: dict | None,
        *,
        wikiru_update: dict | None = None,
        reddit_update: dict | None = None,
    ) -> None:
        """Advance each source checkpoint independently based on its own status."""
        for tag in compute_source_unavailable_tags(
            self._facebook_ok,
            self._bahamut_ok,
            wikiru_ok=self._wikiru_ok,
            reddit_ok=self._reddit_ok,
        ):
            self._source_unavailable.append(tag)

        decisions = decide_checkpoint_actions(
            self._facebook_ok,
            self._bahamut_ok,
            facebook_update,
            bahamut_update,
            wikiru_ok=self._wikiru_ok,
            reddit_ok=self._reddit_ok,
            wikiru_update=wikiru_update,
            reddit_update=reddit_update,
        )
        for source_name, update, should_save in decisions:
            if should_save:
                if source_name == SOURCE_NAME_FACEBOOK:
                    checkpoints.save_facebook(update)
                    logger.info("Facebook checkpoint updated: %s", update)
                elif source_name == SOURCE_NAME_BAHAMUT:
                    checkpoints.save_bahamut(update)
                    logger.info(
                        "Bahamut checkpoint updated: %s",
                        _summarize_bahamut_checkpoint(update),
                    )
                elif source_name == SOURCE_NAME_WIKIRU:
                    checkpoints.save_wikiru(update)
                    logger.info("Wikiru JP checkpoint updated: %s", update)
                elif source_name == SOURCE_NAME_REDDIT:
                    checkpoints.save_reddit(update)
                    logger.info(
                        "Reddit GL checkpoint updated: last_seen=%s seen_count=%d",
                        update.get("last_seen_entry_id"),
                        len(update.get("seen_entry_ids") or []),
                    )
            else:
                failed_map = {
                    SOURCE_NAME_FACEBOOK: not self._facebook_ok,
                    SOURCE_NAME_BAHAMUT: not self._bahamut_ok,
                    SOURCE_NAME_WIKIRU: not self._wikiru_ok,
                    SOURCE_NAME_REDDIT: not self._reddit_ok,
                }
                if failed_map.get(source_name):
                    logger.warning(
                        "%s checkpoint NOT advanced — source_unavailable: %s",
                        source_name,
                        ", ".join(self._source_unavailable),
                    )

    # ── Collector wrappers with error isolation ───────────────────────────────

    def _collect_facebook(self, checkpoint: dict | None) -> tuple[list[dict], dict | None]:
        self._facebook_ok = False
        if not config.ENABLE_FACEBOOK:
            logger.info("Facebook disabled by env (ENABLE_FACEBOOK=false)")
            self._facebook_ok = True
            return [], None
        try:
            result = self.facebook_collector.fetch_recent_posts(checkpoint=checkpoint)
            if not isinstance(result, tuple) or len(result) != 3:
                logger.warning("Facebook collector returned unexpected shape; treating as empty")
                self._facebook_ok = True
                return [], None
            posts, update, error_label = result
            if not isinstance(posts, list):
                self._facebook_ok = True
                return [], None
            if error_label:
                return posts, update
            self._facebook_ok = True
            return posts, update
        except Exception as exc:  # noqa: BLE001
            logger.warning("Facebook collector failed: %s — treating as empty", exc)
            return [], None

    def _collect_bahamut(self, checkpoint: dict | None) -> tuple[list[dict], dict | None]:
        self._bahamut_ok = False
        self._bahamut_error = None
        if not config.ENABLE_BAHAMUT:
            logger.info("Bahamut disabled by env (ENABLE_BAHAMUT=false)")
            self._bahamut_ok = True
            return [], None
        if isinstance(checkpoint, dict) and checkpoint.get("_bahamut_cursor_corrupted"):
            self._bahamut_error = f"cursor_corrupted:{checkpoint.get('_bahamut_cursor_reason')}"
            logger.warning("Bahamut cursor_json corrupted (%s) — fail-closed", self._bahamut_error)
            return [], None
        try:
            posts, update = self.bahamut_collector.fetch_recent_posts(checkpoint=checkpoint)
            if not isinstance(posts, list):
                self._bahamut_error = "invalid_return_type:" + type(posts).__name__
                return [], None
            self._bahamut_ok = True
            return posts, update
        except Exception as exc:  # noqa: BLE001
            self._bahamut_error = f"{type(exc).__name__}:{exc}"
            logger.warning("Bahamut collector failed: %s — fail-closed", self._bahamut_error)
            return [], None

    def _collect_wikiru(self, checkpoint: dict | None) -> tuple[list[dict], dict | None]:
        self._wikiru_ok = False
        if not config.ENABLE_WIKIRU:
            logger.info("Wikiru JP disabled by env (ENABLE_WIKIRU=false)")
            self._wikiru_ok = True
            return [], None
        try:
            posts, update = self.wikiru_collector.fetch_recent_posts(checkpoint=checkpoint)
            if not isinstance(posts, list):
                return [], None
            self._wikiru_ok = True
            return posts, update
        except Exception as exc:  # noqa: BLE001
            logger.warning("Wikiru JP collector failed: %s — treating as empty", exc)
            return [], None

    def _collect_reddit(self, checkpoint: dict | None) -> tuple[list[dict], dict | None]:
        self._reddit_ok = False
        if not config.ENABLE_REDDIT:
            logger.info("Reddit GL disabled by env (ENABLE_REDDIT=false)")
            self._reddit_ok = True
            return [], None
        try:
            result = self.reddit_collector.fetch_recent_posts(checkpoint=checkpoint)
            if isinstance(result, tuple) and len(result) == 3:
                posts, update, error_label = result
            else:
                posts, update = result
                error_label = None
            if not isinstance(posts, list):
                return [], None
            if error_label:
                logger.warning("Reddit GL collector unavailable (%s)", error_label)
                return posts, None
            self._reddit_ok = True
            return posts, update
        except Exception as exc:  # noqa: BLE001
            logger.warning("Reddit GL collector failed: %s — treating as empty", exc)
            return [], None

    # ── Startup health check ──────────────────────────────────────────────────

    def run_startup_health_check(self) -> dict:
        checks: list[dict] = []

        # 1. Storage DB
        try:
            conn = db.get_connection()
            conn.execute("SELECT 1").fetchone()
            conn.close()
            checks.append({"name": "storage_db", "ok": True, "detail": f"reachable at {config.DB_PATH}"})
        except Exception as exc:  # noqa: BLE001
            checks.append({"name": "storage_db", "ok": False, "detail": f"{exc.__class__.__name__}: {exc}"})

        # 2. LLM primary
        if config.LLM_PRIMARY_BASE_URL and config.LLM_PRIMARY_MODEL:
            checks.append({
                "name": "llm_primary",
                "ok": True,
                "detail": f"configured: {config.LLM_PRIMARY_BASE_URL} model={config.LLM_PRIMARY_MODEL}",
            })
        else:
            checks.append({
                "name": "llm_primary",
                "ok": False,
                "detail": "LLM_PRIMARY_BASE_URL or LLM_PRIMARY_MODEL not set",
            })

        # 3. LLM fallback (partial-config guard)
        fallback_set = [
            bool(config.LLM_FALLBACK_BASE_URL),
            bool(config.LLM_FALLBACK_API_KEY),
            bool(config.LLM_FALLBACK_MODEL),
        ]
        fallback_count = sum(fallback_set)
        if fallback_count == 0:
            checks.append({"name": "llm_fallback", "ok": True, "detail": "not configured (single-LLM mode)"})
        elif fallback_count == 3:
            checks.append({
                "name": "llm_fallback",
                "ok": True,
                "detail": f"configured: {config.LLM_FALLBACK_BASE_URL} model={config.LLM_FALLBACK_MODEL}",
            })
        else:
            missing = [
                name
                for name, is_set in zip(
                    ["LLM_FALLBACK_BASE_URL", "LLM_FALLBACK_API_KEY", "LLM_FALLBACK_MODEL"],
                    fallback_set,
                )
                if not is_set
            ]
            checks.append({
                "name": "llm_fallback",
                "ok": False,
                "detail": f"partial config; missing: {', '.join(missing)}",
            })

        # 4. Bluesky publisher credentials
        if config.PUBLISH_DRY_RUN:
            checks.append({"name": "bluesky_publisher", "ok": True, "detail": "dry-run mode"})
        elif config.BLUESKY_HANDLE and config.BLUESKY_APP_PASSWORD:
            checks.append({
                "name": "bluesky_publisher",
                "ok": True,
                "detail": f"handle={config.BLUESKY_HANDLE} app_password=<set>",
            })
        else:
            missing_creds = [
                n for n, v in (
                    ("BLUESKY_HANDLE", config.BLUESKY_HANDLE),
                    ("BLUESKY_APP_PASSWORD", config.BLUESKY_APP_PASSWORD),
                )
                if not v
            ]
            checks.append({
                "name": "bluesky_publisher",
                "ok": False,
                "detail": f"PUBLISH_DRY_RUN=false but missing: {', '.join(missing_creds)}",
            })

        # 5. Publisher formatter health
        try:
            from publisher.formatter import health_check_formatter
            fmt_result = health_check_formatter(server="TW")
            fmt_ok = bool(fmt_result.get("ok"))
            checks.append({
                "name": "publisher_formatter",
                "ok": fmt_ok,
                "detail": f"server=TW checks={len(fmt_result.get('checks', []))} overall={'OK' if fmt_ok else 'FAIL'}",
            })
        except Exception as exc:  # noqa: BLE001
            checks.append({
                "name": "publisher_formatter",
                "ok": False,
                "detail": f"health_check_formatter crashed: {exc.__class__.__name__}: {exc}",
            })

        overall_ok = all(c["ok"] for c in checks)
        passed = sum(1 for c in checks if c["ok"])
        if overall_ok:
            logger.info("Startup health check OK (%d/%d checks passed)", passed, len(checks))
        else:
            failed = [c for c in checks if not c["ok"]]
            logger.warning(
                "Startup health check DEGRADED — %d/%d checks failed: %s",
                len(failed), len(checks),
                "; ".join(f"{c['name']}: {c['detail']}" for c in failed),
            )
        return {"ok": overall_ok, "checks": checks}


_COLD_START_REASON_BY_PLATFORM: dict[str, str] = {
    "bahamut": "bahamut_cold_start_baseline",
    "wikiru_jp": "wikiru_cold_start_baseline",
    "reddit_gl": "reddit_cold_start_baseline",
    "facebook": "facebook_cold_start_baseline",
}


def _baseline_reason_for_platform(
    platform: str,
    cold_start_flags: dict[str, bool],
) -> str | None:
    """Return the cold-start baseline reason when ``platform`` has no checkpoint."""
    norm = (platform or "").lower()
    if cold_start_flags.get(norm) and norm in _COLD_START_REASON_BY_PLATFORM:
        return _COLD_START_REASON_BY_PLATFORM[norm]
    return None


def _build_cold_start_suppression(
    posts: list[dict],
    cold_start_flags: dict[str, bool],
) -> dict[str, str]:
    """Map post_ids from cold-start baseline posts to their suppression reason.

    Three-state contract on ``raw_posts.baseline_suppressed_reason``:
      * Non-empty string: explicitly classified as cold-start baseline at
        ingest (preserved across LLM retries even after checkpoint advances).
      * Empty string ``""``: explicitly classified as non-baseline at ingest.
      * ``None`` (legacy pre-migration / unclassified row): fall back to
        ``cold_start_flags`` so upgrading an older DB with pending pre-checkpoint
        posts retains legacy cold-start baseline suppression safety.
    """
    suppression: dict[str, str] = {}
    for post in posts:
        pid = post.get("id")
        if not pid:
            continue
        marker = post.get("baseline_suppressed_reason")
        if marker is not None:
            if marker:
                suppression[pid] = str(marker)
            continue
        reason = _baseline_reason_for_platform(
            post.get("platform", ""),
            cold_start_flags,
        )
        if reason:
            suppression[pid] = reason
    return suppression


def main():
    emit_startup_identity_once(logger=logger)
    bot = CodeBot()
    bot.llm_filter.probe_response_format_capabilities()
    bot.run_startup_health_check()

    if not bot.run_cycle():
        logger.warning("First run_cycle() returned False; check pipeline_runs for details.")

    schedule.every(config.CYCLE_INTERVAL_HOURS).hours.do(bot.run_cycle)
    logger.info("Scheduler started: running every %d hours", config.CYCLE_INTERVAL_HOURS)

    while True:
        schedule.run_pending()
        time.sleep(60)


if __name__ == "__main__":
    main()
