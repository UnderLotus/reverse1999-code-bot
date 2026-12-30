package pipeline

import (
	"log/slog"

	"github.com/UnderLotus/reverse1999-code-bot/internal/domain"
	"github.com/UnderLotus/reverse1999-code-bot/internal/store"
)

type postContext struct {
	platform  string
	authority string
	sourceURL string
}

type PersistResult struct {
	Inserted           int
	ProvenanceRecorded int
}

func buildPostContextLookup(st *store.Store, postIDs []string, fallback []domain.RawPost) (map[string]postContext, error) {
	ctxMap := make(map[string]postContext, len(fallback))
	for _, p := range fallback {
		if p.ID == "" {
			continue
		}
		ctxMap[p.ID] = postContext{
			platform:  p.Platform,
			authority: domain.AuthorityForPlatform(p.Platform),
			sourceURL: p.URL,
		}
	}

	var missing []string
	seenMissing := make(map[string]struct{})
	for _, id := range postIDs {
		if id == "" {
			continue
		}
		if ctx, ok := ctxMap[id]; !ok || ctx.sourceURL == "" {
			if _, dup := seenMissing[id]; !dup {
				seenMissing[id] = struct{}{}
				missing = append(missing, id)
			}
		}
	}

	if len(missing) > 0 {
		rows, err := st.GetRawPostsByIDs(missing)
		if err != nil {
			return nil, err
		}
		for _, p := range rows {
			ctxMap[p.ID] = postContext{
				platform:  p.Platform,
				authority: domain.AuthorityForPlatform(p.Platform),
				sourceURL: p.URL,
			}
		}
	}
	return ctxMap, nil
}

func PersistExtractions(
	st *store.Store,
	items []domain.ExtractedItem,
	fallbackRawPosts []domain.RawPost,
	coldStartSuppression map[string]string,
) (PersistResult, error) {
	var result PersistResult
	if len(items) == 0 {
		return result, nil
	}

	postIDs := make([]string, 0, len(items))
	for _, it := range items {
		if it.PostID != "" {
			postIDs = append(postIDs, it.PostID)
		}
	}
	ctxLookup, err := buildPostContextLookup(st, postIDs, fallbackRawPosts)
	if err != nil {
		return result, err
	}

	var observations []domain.Observation
	for _, it := range items {
		if !it.HasCode {
			continue
		}
		ctx := ctxLookup[it.PostID]
		auth := ctx.authority
		if auth == "" {
			auth = domain.AuthorityBahamut
		}
		srv := domain.NormalizeServer(it.Server)
		for _, codeStr := range it.CodesFound {
			observations = append(observations, domain.Observation{
				Code:              codeStr,
				CodeNormalized:    domain.NormalizeCode(codeStr),
				Server:            srv,
				ExpiryHint:        it.ExpiryHint,
				RewardDescription: it.RewardDescription,
				SourceURL:         ctx.sourceURL,
				SourceAuthority:   auth,
				CodeInImage:       it.CodeInImage,
				Confidence:        it.Confidence,
				PostID:            it.PostID,
			})
		}
	}
	if len(observations) == 0 {
		return result, nil
	}

	type codeServerKey struct{ code, server string }
	bucketPostIDs := make(map[codeServerKey][]string)
	for _, obs := range observations {
		k := codeServerKey{code: obs.CodeNormalized, server: obs.Server}
		if k.code != "" && k.server != "" && obs.PostID != "" {
			bucketPostIDs[k] = append(bucketPostIDs[k], obs.PostID)
		}
	}

	winners := domain.ReconcileSameCycle(observations)
	type winnerIdentity struct{ code, server, postID string }
	winnerSet := make(map[winnerIdentity]struct{}, len(winners))

	for _, w := range winners {
		if w.Code == "" {
			continue
		}
		winnerSet[winnerIdentity{
			code:   domain.NormalizeCode(w.Code),
			server: domain.NormalizeServer(w.Server),
			postID: w.PostID,
		}] = struct{}{}

		ctx := ctxLookup[w.PostID]
		auth := ctx.authority
		if auth == "" {
			auth = domain.AuthorityBahamut
		}
		k := codeServerKey{code: domain.NormalizeCode(w.Code), server: domain.NormalizeServer(w.Server)}
		observingPIDs := bucketPostIDs[k]
		if len(observingPIDs) == 0 && w.PostID != "" {
			observingPIDs = []string{w.PostID}
		}

		var nonBaselinePIDs []string
		for _, pid := range observingPIDs {
			if _, suppressed := coldStartSuppression[pid]; !suppressed {
				nonBaselinePIDs = append(nonBaselinePIDs, pid)
			}
		}

		publishState := "new"
		suppressedReason := ""
		if len(observingPIDs) > 0 && len(nonBaselinePIDs) == 0 {
			publishState = "baseline_suppressed"
			if r, ok := coldStartSuppression[w.PostID]; ok {
				suppressedReason = r
			} else {
				suppressedReason = coldStartSuppression[observingPIDs[0]]
			}
		}

		outcome, err := st.InsertCodeWithProvenance(store.InsertCodeParams{
			PostID:                  w.PostID,
			Code:                    w.Code,
			Server:                  w.Server,
			SourceAuthority:         auth,
			RewardDescription:       w.RewardDescription,
			ExpiryHint:              w.ExpiryHint,
			CodeInImage:             w.CodeInImage,
			Confidence:              w.Confidence,
			SourceURL:               ctx.sourceURL,
			PublishState:            publishState,
			PublishSuppressedReason: suppressedReason,
		})
		if err != nil {
			return result, err
		}

		if !outcome.Inserted && outcome.CodeID != 0 && len(nonBaselinePIDs) > 0 {
			for _, pid := range nonBaselinePIDs {
				promoted, err := st.PromoteSameCycleBaselineSuppression(outcome.CodeID, pid)
				if err != nil {
					return result, err
				}
				if promoted {
					slog.Info("promoted same-cycle baseline code to new", "code", w.Code, "server", w.Server, "post_id", pid)
					break
				}
			}
		}

		if outcome.Inserted {
			result.Inserted++
			if suppressedReason != "" {
				slog.Info("new code baseline suppressed", "code", w.Code, "server", w.Server, "reason", suppressedReason)
			} else {
				slog.Info("new code extracted", "code", w.Code, "server", w.Server, "authority", auth)
			}
		} else if outcome.ProvenanceRecorded {
			result.ProvenanceRecorded++
			slog.Info("code provenance recorded", "code", w.Code, "server", w.Server, "authority", auth, "post_id", w.PostID)
		}
	}

	// Record loser observations as multi-source provenance.
	for _, obs := range observations {
		if obs.PostID == "" {
			continue
		}
		codeN := domain.NormalizeCode(obs.Code)
		srvN := domain.NormalizeServer(obs.Server)
		if codeN == "" || srvN == "" || srvN == "UNKNOWN" {
			continue
		}
		if _, isWinner := winnerSet[winnerIdentity{code: codeN, server: srvN, postID: obs.PostID}]; isWinner {
			continue
		}
		auth := obs.SourceAuthority
		if auth == "" {
			auth = ctxLookup[obs.PostID].authority
		}
		if auth == "" {
			auth = domain.AuthorityBahamut
		}
		recorded, err := st.RecordCodeProvenanceByCanonical(codeN, srvN, auth, obs.PostID, obs.SourceURL)
		if err != nil {
			return result, err
		}
		if recorded {
			result.ProvenanceRecorded++
			slog.Info("loser observation recorded as provenance", "code", codeN, "server", srvN, "authority", auth, "post_id", obs.PostID)
		}
	}

	return result, nil
}
