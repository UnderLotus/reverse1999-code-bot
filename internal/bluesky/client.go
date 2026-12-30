package bluesky

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"strings"
	"time"

	"github.com/UnderLotus/reverse1999-code-bot/internal/config"
	"github.com/UnderLotus/reverse1999-code-bot/internal/domain"
	"github.com/UnderLotus/reverse1999-code-bot/internal/store"
)

type Publisher struct {
	client      *http.Client
	store       *store.Store
	dryRun      bool
	handle      string
	appPassword string
	serviceURL  string
	minInterval time.Duration
	maxPerHour  int
	now         func() time.Time
}

func NewPublisher(cfg *config.Config, st *store.Store) *Publisher {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.DisableKeepAlives = true
	return &Publisher{
		client: &http.Client{
			Timeout:   cfg.BlueskyTimeout,
			Transport: transport,
		},
		store:       st,
		dryRun:      cfg.PublishDryRun,
		handle:      cfg.BlueskyHandle,
		appPassword: cfg.BlueskyAppPassword,
		serviceURL:  strings.TrimRight(cfg.BlueskyServiceURL, "/"),
		minInterval: cfg.PublishMinInterval,
		maxPerHour:  cfg.PublishMaxPerHour,
		now:         func() time.Time { return time.Now().UTC() },
	}
}

type atprotoError struct {
	StatusCode int
	Body       string
}

func (e *atprotoError) Error() string {
	return fmt.Sprintf("atproto HTTP %d: %s", e.StatusCode, e.Body)
}

func (p *Publisher) PublishBatches(ctx context.Context, batches []PublishBatch) (int, error) {
	if len(batches) == 0 {
		return 0, nil
	}
	if p.dryRun {
		return p.publishDryRun(batches)
	}
	return p.publishLive(ctx, batches)
}

func (p *Publisher) publishDryRun(batches []PublishBatch) (int, error) {
	slog.Info("bluesky dry-run publish", "batches", len(batches))
	published := 0
	for _, b := range batches {
		slog.Info("dry-run queued batch", "codes", b.CodeIDs, "preview", domain.TruncateRunes(b.Text, 80))
		for _, id := range b.CodeIDs {
			if err := p.store.RecordPublishAttempt(store.PublishAttempt{
				CodeID:      id,
				DryRun:      true,
				RequestText: b.Text,
				Status:      "dry_run",
			}); err != nil {
				return published, err
			}
		}
		published++
	}
	return published, nil
}

func (p *Publisher) publishLive(ctx context.Context, batches []PublishBatch) (int, error) {
	if p.handle == "" || p.appPassword == "" {
		return 0, fmt.Errorf("missing BLUESKY_HANDLE or BLUESKY_APP_PASSWORD for live publish")
	}

	can, err := p.canPublish()
	if err != nil {
		return 0, err
	}
	if !can {
		slog.Info("bluesky rate-limit check blocked; skipping batches")
		return 0, nil
	}

	// Authenticate once per publish pass (infrequent cycles stay far below createSession limits
	// and never suffer from stale access tokens across 6-hour sleeps).
	sess, err := p.createSession(ctx)
	if err != nil {
		return 0, fmt.Errorf("bluesky login failed: %w", err)
	}

	published := 0
	for _, b := range batches {
		can, err := p.canPublish()
		if err != nil {
			return published, err
		}
		if !can {
			slog.Info("bluesky rate-limit check blocked remaining batches")
			break
		}

		uri, err := p.createPost(ctx, sess.DID, sess.AccessJWT, b.Text)
		if err != nil {
			var ae *atprotoError
			status := "network_error"
			httpStatus := 0
			isRateLimit := false
			if errors.As(err, &ae) {
				httpStatus = ae.StatusCode
				if ae.StatusCode == http.StatusTooManyRequests {
					status = "rate_limited"
					isRateLimit = true
				} else {
					status = "atproto_error"
				}
			}
			excerpt := domain.TruncateRunes(err.Error(), 500)
			slog.Warn("bluesky post failed", "status", status, "codes", b.CodeIDs, "err", excerpt)
			for _, id := range b.CodeIDs {
				_ = p.store.RecordPublishAttempt(store.PublishAttempt{
					CodeID:          id,
					DryRun:          false,
					RequestText:     b.Text,
					Status:          status,
					HTTPStatus:      httpStatus,
					ResponseExcerpt: excerpt,
				})
			}
			if isRateLimit {
				break
			}
			continue
		}

		slog.Info("bluesky posted batch", "codes", b.CodeIDs, "uri", uri)
		if err := p.store.MarkBatchPublished(b.CodeIDs, b.Text, uri); err != nil {
			return published, fmt.Errorf("mark batch published: %w", err)
		}
		published++
	}
	return published, nil
}

func (p *Publisher) canPublish() (bool, error) {
	if p.dryRun {
		return true, nil
	}
	lastTime, ok, err := p.store.LatestLiveSuccessTime()
	if err != nil {
		return false, err
	}
	if ok && p.minInterval > 0 {
		elapsed := p.now().Sub(lastTime)
		if elapsed < p.minInterval {
			slog.Debug("bluesky min interval not met", "remaining", (p.minInterval - elapsed).Round(time.Second))
			return false, nil
		}
	}
	recent, err := p.store.CountRecentLivePosts(time.Hour)
	if err != nil {
		return false, err
	}
	if recent >= p.maxPerHour {
		slog.Info("bluesky hourly limit reached", "recent", recent, "max", p.maxPerHour)
		return false, nil
	}
	return true, nil
}

type sessionResp struct {
	DID       string `json:"did"`
	AccessJWT string `json:"accessJwt"`
}

func (p *Publisher) createSession(ctx context.Context) (sessionResp, error) {
	body, _ := json.Marshal(map[string]string{
		"identifier": p.handle,
		"password":   p.appPassword,
	})
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, p.serviceURL+"/xrpc/com.atproto.server.createSession", bytes.NewReader(body))
	if err != nil {
		return sessionResp{}, err
	}
	req.Close = true
	req.Header.Set("Content-Type", "application/json")

	resp, err := p.client.Do(req)
	if err != nil {
		return sessionResp{}, err
	}
	defer resp.Body.Close()

	respBytes, err := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
	if err != nil {
		return sessionResp{}, err
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return sessionResp{}, &atprotoError{
			StatusCode: resp.StatusCode,
			Body:       domain.TruncateRunes(strings.TrimSpace(string(respBytes)), 500),
		}
	}
	var out sessionResp
	if err := json.Unmarshal(respBytes, &out); err != nil {
		return sessionResp{}, fmt.Errorf("decode createSession: %w", err)
	}
	if out.DID == "" || out.AccessJWT == "" {
		return sessionResp{}, fmt.Errorf("createSession returned empty did or accessJwt")
	}
	return out, nil
}

func (p *Publisher) createPost(ctx context.Context, did, accessJWT, text string) (string, error) {
	record := map[string]any{
		"$type":     "app.bsky.feed.post",
		"text":      text,
		"createdAt": p.now().UTC().Format(time.RFC3339Nano),
		"langs":     []string{"en"},
	}
	if facets := BuildHashtagFacets(text); len(facets) > 0 {
		record["facets"] = facets
	}
	payload, err := json.Marshal(map[string]any{
		"repo":       did,
		"collection": "app.bsky.feed.post",
		"record":     record,
	})
	if err != nil {
		return "", err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, p.serviceURL+"/xrpc/com.atproto.repo.createRecord", bytes.NewReader(payload))
	if err != nil {
		return "", err
	}
	req.Close = true
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+accessJWT)

	resp, err := p.client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()

	respBytes, err := io.ReadAll(io.LimitReader(resp.Body, 1024*1024))
	if err != nil {
		return "", err
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return "", &atprotoError{
			StatusCode: resp.StatusCode,
			Body:       domain.TruncateRunes(strings.TrimSpace(string(respBytes)), 500),
		}
	}
	var out struct {
		URI string `json:"uri"`
	}
	if err := json.Unmarshal(respBytes, &out); err != nil {
		return "", fmt.Errorf("decode createRecord: %w", err)
	}
	if out.URI == "" {
		return "", fmt.Errorf("createRecord returned empty uri")
	}
	return out.URI, nil
}
