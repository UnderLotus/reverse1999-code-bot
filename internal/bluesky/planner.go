package bluesky

import (
	"slices"
	"sort"
	"strings"
	"time"

	"github.com/UnderLotus/reverse1999-code-bot/internal/domain"
	"github.com/UnderLotus/reverse1999-code-bot/internal/store"
)

const (
	ReasonInvalidServer   = "invalid_or_unknown_server"
	ReasonInvalidCode     = "invalid_code_text"
	ReasonExpired         = "expired_before_publish"
	ReasonDuplicateInPlan = "duplicate_in_plan"
	ReasonDeferred        = "deferred_due_to_300_grapheme_limit"
	ReasonUnformattable   = "unformattable_exceeds_300_graphemes"
)

type PublishBatch struct {
	CodeIDs []int64
	Text    string
}

type SkippedEntry struct {
	ID     int64
	Code   string
	Server string
	Reason string
}

type PublishPlan struct {
	Batches     []PublishBatch
	DeferredIDs []int64
	Skipped     []SkippedEntry
	KeptServers []string
}

func FilterPublishableEntries(entries []domain.PublishableCode, now time.Time) ([]domain.PublishableCode, []SkippedEntry) {
	if now.IsZero() {
		now = time.Now().UTC()
	}
	var eligible []domain.PublishableCode
	var rejected []SkippedEntry
	type key struct{ code, server string }
	seen := make(map[key]struct{})

	for _, raw := range entries {
		code := strings.TrimSpace(raw.Code)
		srv := domain.NormalizeServer(raw.Server)

		if srv != "TW" && srv != "JP" && srv != "GL" {
			rejected = append(rejected, SkippedEntry{ID: raw.ID, Code: code, Server: srv, Reason: ReasonInvalidServer})
			continue
		}
		if !IsLikelyRedeemCode(code) {
			rejected = append(rejected, SkippedEntry{ID: raw.ID, Code: code, Server: srv, Reason: ReasonInvalidCode})
			continue
		}
		if raw.ExpiryParsed != "" {
			if exp, ok := store.ParseDBTimestamp(raw.ExpiryParsed); ok && !exp.After(now) {
				rejected = append(rejected, SkippedEntry{ID: raw.ID, Code: code, Server: srv, Reason: ReasonExpired})
				continue
			}
		}
		k := key{code: domain.NormalizeCode(code), server: srv}
		if _, dup := seen[k]; dup {
			rejected = append(rejected, SkippedEntry{ID: raw.ID, Code: code, Server: srv, Reason: ReasonDuplicateInPlan})
			continue
		}
		seen[k] = struct{}{}

		raw.Code = code
		raw.Server = srv
		eligible = append(eligible, raw)
	}

	sort.SliceStable(eligible, func(i, j int) bool {
		oi, oj := domain.ServerOrder(eligible[i].Server), domain.ServerOrder(eligible[j].Server)
		if oi != oj {
			return oi < oj
		}
		if eligible[i].ExtractedAt != eligible[j].ExtractedAt {
			return eligible[i].ExtractedAt < eligible[j].ExtractedAt
		}
		return eligible[i].ID < eligible[j].ID
	})
	return eligible, rejected
}

func BuildPublishPlan(entries []domain.PublishableCode, maxBatches int, now time.Time) PublishPlan {
	var plan PublishPlan
	if len(entries) == 0 {
		return plan
	}
	if maxBatches < 1 {
		maxBatches = 1
	}

	eligible, rejected := FilterPublishableEntries(entries, now)
	plan.Skipped = append(plan.Skipped, rejected...)
	if len(eligible) == 0 {
		return plan
	}

	remaining := eligible
	appendServers := func(srvs []string) {
		for _, s := range srvs {
			if !slices.Contains(plan.KeptServers, s) {
				plan.KeptServers = append(plan.KeptServers, s)
			}
		}
	}

	for len(remaining) > 0 && len(plan.Batches) < maxBatches {
		if res, ok := FormatCompositePost(remaining); ok {
			keptIDs := make([]int64, len(res.Kept))
			keptSet := make(map[int64]struct{}, len(res.Kept))
			for i, e := range res.Kept {
				keptIDs[i] = e.ID
				keptSet[e.ID] = struct{}{}
			}
			plan.Batches = append(plan.Batches, PublishBatch{CodeIDs: keptIDs, Text: res.Text})
			appendServers(res.ServersInPost)
			remaining = filterOutIDs(remaining, keptSet)
			continue
		}

		// Isolate individual entries that cannot fit even alone.
		var formattable []domain.PublishableCode
		for _, e := range remaining {
			if _, ok := FormatCompositePost([]domain.PublishableCode{e}); ok {
				formattable = append(formattable, e)
			} else {
				plan.Skipped = append(plan.Skipped, SkippedEntry{
					ID: e.ID, Code: e.Code, Server: e.Server, Reason: ReasonUnformattable,
				})
			}
		}
		if len(formattable) == 0 {
			remaining = nil
			break
		}

		if res, ok := FormatCompositePost(formattable); ok {
			keptIDs := make([]int64, len(res.Kept))
			keptSet := make(map[int64]struct{}, len(res.Kept))
			for i, e := range res.Kept {
				keptIDs[i] = e.ID
				keptSet[e.ID] = struct{}{}
			}
			plan.Batches = append(plan.Batches, PublishBatch{CodeIDs: keptIDs, Text: res.Text})
			appendServers(res.ServersInPost)
			remaining = filterOutIDs(formattable, keptSet)
			continue
		}

		// Per-server fallback when multi-server headers exceed budget.
		var nextRemaining []domain.PublishableCode
		bySrv := make(map[string][]domain.PublishableCode)
		for _, e := range formattable {
			bySrv[e.Server] = append(bySrv[e.Server], e)
		}
		for _, srv := range domain.CanonicalServers {
			srvEntries := bySrv[srv]
			if len(srvEntries) == 0 {
				continue
			}
			if len(plan.Batches) >= maxBatches {
				nextRemaining = append(nextRemaining, srvEntries...)
				continue
			}
			if res, ok := FormatCompositePost(srvEntries); ok {
				keptIDs := make([]int64, len(res.Kept))
				keptSet := make(map[int64]struct{}, len(res.Kept))
				for i, e := range res.Kept {
					keptIDs[i] = e.ID
					keptSet[e.ID] = struct{}{}
				}
				plan.Batches = append(plan.Batches, PublishBatch{CodeIDs: keptIDs, Text: res.Text})
				appendServers([]string{srv})
				nextRemaining = append(nextRemaining, filterOutIDs(srvEntries, keptSet)...)
			} else {
				for _, e := range srvEntries {
					plan.Skipped = append(plan.Skipped, SkippedEntry{
						ID: e.ID, Code: e.Code, Server: srv, Reason: ReasonUnformattable,
					})
				}
			}
		}
		remaining = nextRemaining
		break
	}

	for _, e := range remaining {
		plan.DeferredIDs = append(plan.DeferredIDs, e.ID)
		plan.Skipped = append(plan.Skipped, SkippedEntry{
			ID: e.ID, Code: e.Code, Server: e.Server, Reason: ReasonDeferred,
		})
	}
	return plan
}

func filterOutIDs(entries []domain.PublishableCode, drop map[int64]struct{}) []domain.PublishableCode {
	var out []domain.PublishableCode
	for _, e := range entries {
		if _, ok := drop[e.ID]; !ok {
			out = append(out, e)
		}
	}
	return out
}
