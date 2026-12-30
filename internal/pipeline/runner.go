package pipeline

import (
	"context"
	"fmt"
	"log/slog"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/UnderLotus/reverse1999-code-bot/internal/bluesky"
	"github.com/UnderLotus/reverse1999-code-bot/internal/collector"
	"github.com/UnderLotus/reverse1999-code-bot/internal/config"
	"github.com/UnderLotus/reverse1999-code-bot/internal/domain"
	"github.com/UnderLotus/reverse1999-code-bot/internal/llm"
	"github.com/UnderLotus/reverse1999-code-bot/internal/store"
)

type FacebookSource interface {
	Fetch(ctx context.Context, cp *store.FacebookCheckpoint) ([]domain.RawPost, *store.FacebookCheckpoint, error)
}

type BahamutSource interface {
	Fetch(ctx context.Context, cp *store.BahamutCheckpoint) ([]domain.RawPost, *store.BahamutCheckpoint, error)
}

type WikiruSource interface {
	Fetch(ctx context.Context, cp *store.WikiruCheckpoint) ([]domain.RawPost, *store.WikiruCheckpoint, error)
}

type RedditSource interface {
	Fetch(ctx context.Context, cp *store.RedditCheckpoint) ([]domain.RawPost, *store.RedditCheckpoint, error)
}

type Extractor interface {
	ProbeCapabilities(ctx context.Context) map[string]string
	ExtractCodes(ctx context.Context, posts []domain.RawPost) llm.ExtractResult
}

type Publisher interface {
	PublishBatches(ctx context.Context, batches []bluesky.PublishBatch) (int, error)
}

type Bot struct {
	cfg       *config.Config
	store     *store.Store
	facebook  FacebookSource
	bahamut   BahamutSource
	wikiru    WikiruSource
	reddit    RedditSource
	extractor Extractor
	publisher Publisher
	now       func() time.Time
}

func NewBot(cfg *config.Config, st *store.Store) *Bot {
	recorder := func(postID string, batchIndex int, promptExcerpt, responseJSON string, success bool, errMsg string) {
		if err := st.RecordLLMAttempt(postID, batchIndex, promptExcerpt, responseJSON, success, errMsg); err != nil {
			slog.Warn("record llm attempt failed", "post_id", postID, "err", err)
		}
	}
	return &Bot{
		cfg:       cfg,
		store:     st,
		facebook:  collector.NewFacebookCollector(cfg),
		bahamut:   collector.NewBahamutCollector(cfg),
		wikiru:    collector.NewWikiruCollector(cfg),
		reddit:    collector.NewRedditCollector(cfg),
		extractor: llm.NewClient(cfg, recorder),
		publisher: bluesky.NewPublisher(cfg, st),
		now:       func() time.Time { return time.Now().UTC() },
	}
}

func (b *Bot) ProbeLLM(ctx context.Context) map[string]string {
	return b.extractor.ProbeCapabilities(ctx)
}

func (b *Bot) RunStartupCheck(ctx context.Context) bool {
	ok := true
	if err := b.store.Ping(ctx); err != nil {
		slog.Warn("startup check failed: storage_db", "err", err)
		ok = false
	}
	if !b.cfg.HasPrimaryLLM() {
		slog.Warn("startup check failed: llm_primary not configured")
		ok = false
	}
	if missing := b.cfg.FallbackPartialMissing(); len(missing) > 0 {
		slog.Warn("startup check failed: llm_fallback partial config", "missing", missing)
		ok = false
	}
	if !b.cfg.PublishDryRun && (b.cfg.BlueskyHandle == "" || b.cfg.BlueskyAppPassword == "") {
		slog.Warn("startup check failed: live publish enabled without BLUESKY_HANDLE/BLUESKY_APP_PASSWORD")
		ok = false
	}
	if ok {
		slog.Info("startup health check OK", "db", b.cfg.DBPath, "dry_run", b.cfg.PublishDryRun)
	}
	return ok
}

func (b *Bot) RunCycle(ctx context.Context) bool {
	runID, err := b.store.StartPipelineRun()
	if err != nil {
		slog.Error("failed to start pipeline run", "err", err)
		return false
	}
	slog.Info("starting cycle", "run_id", runID)

	var (
		metrics          store.RunMetrics
		errorParts       []string
		llmAttempted     int
		llmSucceeded     int
		llmFailedBatches bool
		unavailTags      []string
	)
	appendErr := func(s string) {
		if s == "" {
			return
		}
		if !slices.Contains(errorParts, s) {
			errorParts = append(errorParts, s)
		}
	}

	fbCP, err := b.store.LoadFacebookCheckpoint(b.cfg.FacebookAccountLabel)
	if err != nil {
		slog.Warn("load facebook checkpoint failed", "err", err)
	}
	bhCP, err := b.store.LoadBahamutCheckpoint()
	if err != nil {
		slog.Warn("load bahamut checkpoint failed", "err", err)
	}
	wkCP, err := b.store.LoadWikiruCheckpoint()
	if err != nil {
		slog.Warn("load wikiru checkpoint failed", "err", err)
	}
	rdCP, err := b.store.LoadRedditCheckpoint()
	if err != nil {
		slog.Warn("load reddit checkpoint failed", "err", err)
	}

	coldStartFlags := map[string]bool{
		domain.PlatformFacebook: fbCP == nil,
		domain.PlatformBahamut:  bhCP == nil,
		domain.PlatformWikiru:   wkCP == nil,
		domain.PlatformReddit:   rdCP == nil,
	}

	// Step 0: Resume incomplete extractions (no publishing here).
	resumePosts, err := b.store.GetUnprocessedPosts(200, b.cfg.LLMRetryMinInterval)
	if err != nil {
		appendErr("resume_query_failed:" + err.Error())
		slog.Error("resume query failed", "err", err)
	} else if len(resumePosts) > 0 {
		slog.Info("resuming unprocessed posts", "count", len(resumePosts))
		ex := b.extractor.ExtractCodes(ctx, resumePosts)
		metrics.LLMBatches += ex.BatchesAttempted
		llmAttempted += ex.BatchesAttempted
		llmSucceeded += ex.BatchesSucceeded
		if len(ex.Failures) > 0 {
			llmFailedBatches = true
			appendErr(formatBatchFailure("llm_extraction_failed(resume)", ex.Failures, ex.BatchesAttempted))
		}
		coldMap := buildColdStartSuppressionMap(resumePosts, coldStartFlags)
		pr, pErr := PersistExtractions(b.store, ex.Items, resumePosts, coldMap)
		if pErr != nil {
			appendErr("resume_persist_failed:" + pErr.Error())
			slog.Error("resume persist failed", "err", pErr)
		} else {
			metrics.CodesInserted += pr.Inserted
			if err := b.store.MarkLLMPostCompletions(ex.CompletedPostIDs); err != nil {
				appendErr("resume_mark_completions_failed:" + err.Error())
			}
		}
	}

	// Step 1–2: Collect from all 4 active sources.
	var (
		fbOK, bhOK, wkOK, rdOK = true, true, true, true
		fbPosts, bhPosts, wkPosts, rdPosts []domain.RawPost
		fbUpdate *store.FacebookCheckpoint
		bhUpdate *store.BahamutCheckpoint
		wkUpdate *store.WikiruCheckpoint
		rdUpdate *store.RedditCheckpoint
	)

	if b.cfg.EnableFacebook {
		fbPosts, fbUpdate, err = b.facebook.Fetch(ctx, fbCP)
		if err != nil {
			fbOK = false
			slog.Warn("facebook collector failed", "err", err)
		}
	}
	if b.cfg.EnableBahamut {
		if bhCP != nil && bhCP.Corrupted {
			bhOK = false
			slog.Warn("bahamut checkpoint corrupted; fail-closed", "reason", bhCP.CorruptedReason)
		} else {
			bhPosts, bhUpdate, err = b.bahamut.Fetch(ctx, bhCP)
			if err != nil {
				bhOK = false
				slog.Warn("bahamut collector failed", "err", err)
			}
		}
	}
	if b.cfg.EnableWikiru {
		wkPosts, wkUpdate, err = b.wikiru.Fetch(ctx, wkCP)
		if err != nil {
			wkOK = false
			slog.Warn("wikiru collector failed", "err", err)
		}
	}
	if b.cfg.EnableReddit {
		rdPosts, rdUpdate, err = b.reddit.Fetch(ctx, rdCP)
		if err != nil {
			rdOK = false
			slog.Warn("reddit collector failed", "err", err)
		}
	}

	allPosts := make([]domain.RawPost, 0, len(fbPosts)+len(bhPosts)+len(wkPosts)+len(rdPosts))
	allPosts = append(allPosts, fbPosts...)
	allPosts = append(allPosts, bhPosts...)
	allPosts = append(allPosts, wkPosts...)
	allPosts = append(allPosts, rdPosts...)
	metrics.PostsCollected = len(allPosts)

	slog.Info("collected posts",
		"total", len(allPosts),
		"facebook", len(fbPosts),
		"bahamut", len(bhPosts),
		"wikiru", len(wkPosts),
		"reddit", len(rdPosts),
	)

	// Step 3: Persist new raw posts with explicit 3-state baseline marker.
	var newPosts []domain.RawPost
	for _, p := range allPosts {
		marker := ""
		if coldStartFlags[strings.ToLower(p.Platform)] {
			if r, ok := domain.ColdStartReasonForPlatform(p.Platform); ok {
				marker = r
			}
		}
		p.BaselineSuppressedReason = &marker
		rid := runID
		p.IngestedRunID = &rid

		inserted, rejected, err := b.store.InsertRawPost(p)
		if err != nil {
			appendErr("insert_raw_post_failed:" + err.Error())
			slog.Error("insert raw post failed", "post_id", p.ID, "err", err)
			continue
		}
		if rejected {
			slog.Warn("rejected legacy &last=1 raw post", "post_id", p.ID, "url", p.URL)
			continue
		}
		if inserted {
			newPosts = append(newPosts, p)
		}
	}
	metrics.PostsNew = len(newPosts)

	// Step 4–5: LLM extraction -> authoritative reconciliation -> persist.
	if len(newPosts) > 0 {
		ex := b.extractor.ExtractCodes(ctx, newPosts)
		metrics.LLMBatches += ex.BatchesAttempted
		llmAttempted += ex.BatchesAttempted
		llmSucceeded += ex.BatchesSucceeded
		slog.Info("llm extraction finished",
			"input_posts", ex.InputPosts,
			"rows", len(ex.Items),
			"batches_succeeded", ex.BatchesSucceeded,
			"batches_attempted", ex.BatchesAttempted,
			"failures", len(ex.Failures),
		)
		if len(ex.Failures) > 0 {
			llmFailedBatches = true
			appendErr(formatBatchFailure("llm_extraction_failed", ex.Failures, ex.BatchesAttempted))
		}
		coldMap := buildColdStartSuppressionMap(newPosts, coldStartFlags)
		pr, pErr := PersistExtractions(b.store, ex.Items, allPosts, coldMap)
		if pErr != nil {
			appendErr("persist_failed:" + pErr.Error())
			slog.Error("persist extractions failed", "err", pErr)
		} else {
			metrics.CodesInserted += pr.Inserted
			if err := b.store.MarkLLMPostCompletions(ex.CompletedPostIDs); err != nil {
				appendErr("mark_completions_failed:" + err.Error())
			}
		}
	}

	// Step 6: Mark expired codes.
	if _, err := b.store.MarkExpiredCodes(); err != nil {
		appendErr("mark_expired_failed:" + err.Error())
		slog.Error("mark expired codes failed", "err", err)
	}

	// Step 7: Unified publish pass (backlog + fresh codes together).
	if err := b.publishPending(ctx, &metrics); err != nil {
		appendErr("publish_failed:" + err.Error())
		slog.Error("publish failed", "err", err)
	}

	// Step 8: Per-source independent checkpoint updates.
	unavailTags = domain.ComputeSourceUnavailableTags(fbOK, bhOK, wkOK, rdOK)
	if fbOK && fbUpdate != nil {
		if err := b.store.SaveFacebookCheckpoint(b.cfg.FacebookAccountLabel, *fbUpdate); err != nil {
			slog.Error("save facebook checkpoint failed", "err", err)
		} else {
			slog.Info("facebook checkpoint updated", "guid", fbUpdate.LastSeenGUID)
		}
	}
	if bhOK && bhUpdate != nil {
		if err := b.store.SaveBahamutCheckpoint(*bhUpdate); err != nil {
			slog.Error("save bahamut checkpoint failed", "err", err)
		} else {
			slog.Info("bahamut checkpoint updated", "transport", bhUpdate.LastCompletedTransport, "sha", domain.TruncateRunes(bhUpdate.LastSeenTextSHA256, 12))
		}
	}
	if wkOK && wkUpdate != nil {
		if err := b.store.SaveWikiruCheckpoint(*wkUpdate); err != nil {
			slog.Error("save wikiru checkpoint failed", "err", err)
		} else {
			slog.Info("wikiru checkpoint updated", "semantic_sha", domain.TruncateRunes(wkUpdate.LastSeenCodePayloadSHA256, 12))
		}
	}
	if rdOK && rdUpdate != nil {
		if err := b.store.SaveRedditCheckpoint(*rdUpdate); err != nil {
			slog.Error("save reddit checkpoint failed", "err", err)
		} else {
			slog.Info("reddit checkpoint updated", "last_seen", rdUpdate.LastSeenEntryID, "seen_count", len(rdUpdate.SeenEntryIDs))
		}
	}

	// Step 9–10: Finalize pipeline_runs & retention cleanup.
	serverHealthFail := domain.HasServerHealthFail(unavailTags)
	for _, t := range unavailTags {
		appendErr(t)
	}
	if serverHealthFail {
		appendErr(domain.TagServerHealthFail)
	}

	streak, llmAlarm := b.updateLLMFailStreak(llmAttempted, llmSucceeded)
	if llmAlarm {
		slog.Error("llm consecutive failure alarm", "streak", streak, "threshold", b.cfg.LLMFailAlarmThreshold)
		appendErr(fmt.Sprintf("llm_fail_count=%d", streak))
	}

	pipelineFailed := serverHealthFail || llmAlarm || llmFailedBatches || ctx.Err() != nil
	status := "done"
	if pipelineFailed {
		status = "failed"
	}
	errMsg := strings.Join(errorParts, "; ")
	unavailStr := strings.Join(unavailTags, ",")
	if err := b.store.FinishPipelineRun(runID, status, metrics, errMsg, unavailStr); err != nil {
		slog.Error("finish pipeline run failed", "run_id", runID, "err", err)
	}

	if stats, err := b.store.CleanupRawData(b.cfg.RawJSONRetentionDays, b.cfg.RawJSONRetentionMaxRows, b.cfg.LLMAttemptRetentionDays); err != nil {
		slog.Warn("raw data cleanup failed", "err", err)
	} else if stats.RawJSONCleared > 0 || stats.LLMAttemptsCleared > 0 {
		slog.Info("raw data cleanup", "raw_json_cleared", stats.RawJSONCleared, "llm_attempts_cleared", stats.LLMAttemptsCleared)
	}

	slog.Info("cycle complete", "run_id", runID, "status", status, "error", errMsg)
	return errMsg == ""
}

func (b *Bot) publishPending(ctx context.Context, metrics *store.RunMetrics) error {
	unpublished, err := b.store.GetUnpublishedCodes()
	if err != nil {
		return err
	}
	if len(unpublished) == 0 {
		if bd, err := b.store.GetQueueBreakdown30d(); err == nil {
			slog.Info("no unpublished codes",
				"expired_30d", bd.Expired,
				"suppressed_30d", bd.Suppressed,
				"published_30d", bd.AlreadyPublished,
				"total_30d", bd.Total,
			)
		}
		return nil
	}

	plan := bluesky.BuildPublishPlan(unpublished, b.cfg.PublishMaxBatchesCycle, b.now())
	if len(plan.Skipped) > 0 {
		counts := make(map[string]int)
		for _, s := range plan.Skipped {
			counts[s.Reason]++
		}
		slog.Warn("publish planner skipped/deferred codes", "count", len(plan.Skipped), "reasons", counts)
	}
	if len(plan.Batches) == 0 {
		slog.Info("publish planner produced 0 batches")
		return nil
	}

	published, err := b.publisher.PublishBatches(ctx, plan.Batches)
	metrics.PublishedCount = published
	if err != nil {
		return err
	}

	plannedCodes := 0
	for _, batch := range plan.Batches {
		plannedCodes += len(batch.CodeIDs)
	}
	mode := "live"
	if b.cfg.PublishDryRun {
		mode = "dry-run"
	}
	slog.Info("publish pass finished",
		"mode", mode,
		"batches_completed", published,
		"batches_planned", len(plan.Batches),
		"codes_planned", plannedCodes,
		"servers", plan.KeptServers,
		"deferred", len(plan.DeferredIDs),
	)
	return nil
}

func (b *Bot) updateLLMFailStreak(attempted, succeeded int) (int, bool) {
	threshold := max(1, b.cfg.LLMFailAlarmThreshold)
	raw, _ := b.store.GetSetting("llm_fail_streak", "0")
	current, _ := strconv.Atoi(raw)
	if attempted <= 0 {
		return current, false
	}
	if succeeded > 0 {
		_ = b.store.SetSetting("llm_fail_streak", "0")
		_ = b.store.SetSetting("llm_fail_alarm_v1", "0")
		return 0, false
	}
	next := current + 1
	_ = b.store.SetSetting("llm_fail_streak", strconv.Itoa(next))
	if next < threshold {
		return next, false
	}
	alarmed, _ := b.store.GetSetting("llm_fail_alarm_v1", "0")
	if alarmed == "1" {
		return next, false
	}
	_ = b.store.SetSetting("llm_fail_alarm_v1", "1")
	return next, true
}

func buildColdStartSuppressionMap(posts []domain.RawPost, coldStartFlags map[string]bool) map[string]string {
	out := make(map[string]string)
	for _, p := range posts {
		if p.ID == "" {
			continue
		}
		// 3-state contract:
		// - non-nil non-empty string -> baseline post
		// - non-nil empty string ""  -> explicitly non-baseline post
		// - nil (legacy DB row)      -> fall back to current coldStartFlags
		if p.BaselineSuppressedReason != nil {
			if *p.BaselineSuppressedReason != "" {
				out[p.ID] = *p.BaselineSuppressedReason
			}
			continue
		}
		if coldStartFlags[strings.ToLower(p.Platform)] {
			if reason, ok := domain.ColdStartReasonForPlatform(p.Platform); ok {
				out[p.ID] = reason
			}
		}
	}
	return out
}

func formatBatchFailure(prefix string, failures []llm.BatchFailure, attempted int) string {
	first := failures[0]
	return fmt.Sprintf("%s:%d/%d batches; primary=%s; fallback=%s; first_batch_post_ids=%v",
		prefix, len(failures), attempted, first.PrimaryError, first.FallbackError, first.PostIDs)
}
