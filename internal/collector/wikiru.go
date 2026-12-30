package collector

import (
	"context"
	"log/slog"
	"net/http"
	"time"

	"github.com/UnderLotus/reverse1999-code-bot/internal/config"
	"github.com/UnderLotus/reverse1999-code-bot/internal/domain"
	"github.com/UnderLotus/reverse1999-code-bot/internal/store"
)

const WikiruAccount = "Wikiru_JP"

type WikiruCollector struct {
	client          *http.Client
	retry           RetryPolicy
	pageURL         string
	jinaBaseURL     string
	jinaMaxBytes    int64
	snippetMaxRunes int
	excerptMaxRunes int
	uaIdx           int
	now             func() time.Time
}

func NewWikiruCollector(cfg *config.Config) *WikiruCollector {
	return &WikiruCollector{
		client:          NewHTTPClient(cfg.WikiruRequestTimeout),
		retry:           RetryPolicy{MaxAttempts: cfg.WebRetryMaxAttempts, Backoff: cfg.WebRetryBackoff},
		pageURL:         cfg.WikiruPageURL,
		jinaBaseURL:     cfg.JinaReaderBaseURL,
		jinaMaxBytes:    cfg.JinaReaderMaxBodyBytes,
		snippetMaxRunes: cfg.CheckpointSnippetMaxRune,
		excerptMaxRunes: cfg.RawPayloadExcerptMaxRune,
		now:             func() time.Time { return time.Now().UTC() },
	}
}

func (c *WikiruCollector) fetchSource(ctx context.Context) (string, string, error) {
	md, err := FetchJinaMarkdown(ctx, c.client, c.retry, c.jinaBaseURL, c.pageURL, c.jinaMaxBytes, "wikiru_jp_jina")
	if err == nil {
		return md, "wikiru_jp_jina_markdown", nil
	}
	slog.Warn("wikiru jina fetch failed; falling back to direct html", "err", err)

	ua := defaultUserAgents[c.uaIdx%len(defaultUserAgents)]
	c.uaIdx++
	headers := map[string]string{
		"User-Agent":      ua,
		"Accept":          "text/html,application/xhtml+xml",
		"Accept-Language": "ja,en;q=0.8",
		"Connection":      "close",
	}
	body, err := FetchWithRetry(ctx, c.retry, "wikiru_jp_page", func(ctx context.Context) ([]byte, error) {
		b, _, err := FetchBoundedGET(ctx, c.client, c.pageURL, headers, 4*1024*1024, "wikiru_jp_page")
		return b, err
	})
	if err != nil {
		return "", "", err
	}
	return HTMLToReadableText(string(body)), "wikiru_jp_direct_text", nil
}

func (c *WikiruCollector) Fetch(ctx context.Context, cp *store.WikiruCheckpoint) ([]domain.RawPost, *store.WikiruCheckpoint, error) {
	content, sourceKind, err := c.fetchSource(ctx)
	if err != nil {
		return nil, nil, err
	}

	rawSHA := sha256Hex(content)
	body := ExtractMarkdownBody(content)
	semanticSHA := sha256Hex(body)

	priorSemantic := ""
	priorLegacy := ""
	if cp != nil {
		priorSemantic = cp.LastSeenCodePayloadSHA256
		priorLegacy = cp.LastSeenTextSHA256
	}

	if semanticSHA == priorSemantic || (priorSemantic == "" && priorLegacy == semanticSHA) {
		slog.Info("wikiru unchanged", "semantic_sha", semanticSHA[:12])
		return nil, nil, nil
	}

	update := &store.WikiruCheckpoint{
		LastSeenCodePayloadSHA256: semanticSHA,
		LastSeenTextSHA256:        rawSHA,
		LastSeenURL:               c.pageURL,
		LastSeenTextSnippet:       domain.TruncateRunes(body, c.snippetMaxRunes),
	}

	if priorSemantic == "" && priorLegacy == rawSHA {
		slog.Info("wikiru legacy checkpoint migrated to semantic_sha", "semantic_sha", semanticSHA[:12])
		return nil, update, nil
	}

	post := domain.RawPost{
		ID:                "wikiru_jp_" + rawSHA[:12],
		Server:            "JP",
		Account:           WikiruAccount,
		Platform:          domain.PlatformWikiru,
		Text:              content,
		CreatedAt:         c.now().Format(time.RFC3339),
		URL:               c.pageURL,
		RawPayloadSHA256:  rawSHA,
		RawPayloadExcerpt: domain.TruncateRunes(content, c.excerptMaxRunes),
		RawSourceKind:     sourceKind,
	}

	slog.Info("wikiru page changed", "raw_sha", rawSHA[:12], "semantic_sha", semanticSHA[:12])
	return []domain.RawPost{post}, update, nil
}
