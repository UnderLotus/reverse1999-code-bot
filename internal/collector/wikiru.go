package collector

import (
	"context"
	"log/slog"
	"net/http"
	"strings"
	"time"

	"golang.org/x/net/html"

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

func (c *WikiruCollector) fetchDirectHTML(ctx context.Context) (string, error) {
	ua := defaultUserAgents[c.uaIdx%len(defaultUserAgents)]
	c.uaIdx++
	headers := map[string]string{
		"User-Agent":      ua,
		"Accept":          "text/html,application/xhtml+xml",
		"Accept-Language": "ja,en;q=0.8",
		"Connection":      "close",
	}
	return FetchWithRetry(ctx, c.retry, "wikiru_jp_page", func(ctx context.Context) (string, error) {
		b, _, err := FetchBoundedGET(ctx, c.client, c.pageURL, headers, 4*1024*1024, "wikiru_jp_page")
		if err != nil {
			return "", err
		}
		text := strings.TrimSpace(string(b))
		if text == "" {
			return "", &ReaderError{Reason: "wikiru_empty_response"}
		}
		if hasChallengeMarker(text) {
			return "", &ReaderError{Reason: "wikiru_challenge_response"}
		}
		return text, nil
	})
}

func (c *WikiruCollector) fetchJinaHTML(ctx context.Context) (string, error) {
	readerURL := strings.TrimRight(c.jinaBaseURL, "/") + "/" + c.pageURL
	headers := map[string]string{
		"Accept":         "text/html",
		"X-No-Cache":     "true",
		"X-Respond-With": "html",
		"X-Engine":       "auto",
		"Connection":     "close",
	}
	return FetchWithRetry(ctx, c.retry, "wikiru_jp_jina_html", func(ctx context.Context) (string, error) {
		b, _, err := FetchBoundedGET(ctx, c.client, readerURL, headers, c.jinaMaxBytes, "wikiru_jp_jina_html")
		if err != nil {
			return "", err
		}
		text := strings.TrimSpace(string(b))
		if text == "" {
			return "", &ReaderError{Reason: "jina_empty_response"}
		}
		if hasChallengeMarker(text) {
			return "", &ReaderError{Reason: "jina_challenge_response"}
		}
		return text, nil
	})
}

func (c *WikiruCollector) fetchSource(ctx context.Context) (string, string, string, error) {
	raw, err := c.fetchDirectHTML(ctx)
	if err == nil {
		body, isHTML := extractWikiruBody(raw)
		if body != "" {
			kind := "wikiru_jp_direct_text"
			if isHTML {
				kind = "wikiru_jp_direct_html"
			}
			return raw, body, kind, nil
		}
		err = &ReaderError{Reason: "wikiru_empty_body"}
	}
	slog.Warn("wikiru direct html fetch failed; falling back to jina html", "err", err)

	raw, err = c.fetchJinaHTML(ctx)
	if err != nil {
		return "", "", "", err
	}
	body, isHTML := extractWikiruBody(raw)
	if body == "" {
		return "", "", "", &ReaderError{Reason: "wikiru_jina_empty_body"}
	}
	kind := "wikiru_jp_jina_markdown"
	if isHTML {
		kind = "wikiru_jp_jina_html"
	}
	return raw, body, kind, nil
}

func (c *WikiruCollector) Fetch(ctx context.Context, cp *store.WikiruCheckpoint) ([]domain.RawPost, *store.WikiruCheckpoint, error) {
	rawContent, body, sourceKind, err := c.fetchSource(ctx)
	if err != nil {
		return nil, nil, err
	}

	rawSHA := sha256Hex(rawContent)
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
		ID:                "wikiru_jp_" + semanticSHA[:12],
		Server:            "JP",
		Account:           WikiruAccount,
		Platform:          domain.PlatformWikiru,
		Text:              body,
		CreatedAt:         c.now().Format(time.RFC3339),
		URL:               c.pageURL,
		RawPayloadSHA256:  rawSHA,
		RawPayloadExcerpt: domain.TruncateRunes(body, c.excerptMaxRunes),
		RawSourceKind:     sourceKind,
	}

	slog.Info("wikiru page changed", "raw_sha", rawSHA[:12], "semantic_sha", semanticSHA[:12], "bytes", len(body))
	return []domain.RawPost{post}, update, nil
}

func hasChallengeMarker(text string) bool {
	head := text
	if len(head) > 4096 {
		head = head[:4096]
	}
	lower := strings.ToLower(head)
	for _, marker := range challengeMarkers {
		if strings.Contains(lower, marker) {
			return true
		}
	}
	return false
}

func looksLikeHTML(text string) bool {
	head := text
	if len(head) > 2048 {
		head = head[:2048]
	}
	lower := strings.ToLower(head)
	if strings.Contains(lower, "markdown content:") {
		return false
	}
	for _, tok := range []string{"<!doctype html", "<html", "<head", "<body", "<div", "<table", "<main", "<article"} {
		if strings.Contains(lower, tok) {
			return true
		}
	}
	return false
}

func extractWikiruBody(raw string) (string, bool) {
	if looksLikeHTML(raw) {
		return RenderWikiruHTML(raw), true
	}
	return ExtractMarkdownBody(raw), false
}

// RenderWikiruHTML extracts visible content from the main article container
// (#body in PukiWiki, falling back to <main>/<body>/document) while skipping
// non-content elements and elements hidden via hidden/display:none.
func RenderWikiruHTML(rawHTML string) string {
	doc, err := html.Parse(strings.NewReader(rawHTML))
	if err != nil {
		return strings.TrimSpace(rawHTML)
	}

	root := selectWikiruContentRoot(doc)

	var lines []string
	var buf strings.Builder

	flush := func() {
		if buf.Len() == 0 {
			return
		}
		if s := strings.Join(strings.Fields(buf.String()), " "); s != "" {
			lines = append(lines, s)
		}
		buf.Reset()
	}

	var walk func(*html.Node)
	walk = func(n *html.Node) {
		switch n.Type {
		case html.TextNode:
			buf.WriteString(n.Data)
			return
		case html.ElementNode:
			tag := strings.ToLower(n.Data)
			if isSkippedWikiruTag(tag) || isHiddenElement(n) {
				return
			}
			if tag == "br" {
				buf.WriteByte(' ')
				return
			}
			if tag == "table" {
				flush()
				lines = append(lines, renderWikiruTableLines(n)...)
				return
			}
			if level := headingLevel(tag); level > 0 {
				flush()
				if heading := visibleInlineText(n); heading != "" {
					lines = append(lines, strings.Repeat("#", level)+" "+heading)
				}
				return
			}
			if isBlockWikiruTag(tag) {
				flush()
				for c := n.FirstChild; c != nil; c = c.NextSibling {
					walk(c)
				}
				flush()
				return
			}
		}
		for c := n.FirstChild; c != nil; c = c.NextSibling {
			walk(c)
		}
	}

	walk(root)
	flush()
	return strings.Join(lines, "\n")
}

func selectWikiruContentRoot(doc *html.Node) *html.Node {
	if bodies := findElements(doc, func(n *html.Node) bool {
		return strings.EqualFold(n.Data, "div") && getAttr(n, "id") == "body"
	}); len(bodies) > 0 {
		return bodies[0]
	}
	if mains := findElements(doc, func(n *html.Node) bool {
		return strings.EqualFold(n.Data, "main")
	}); len(mains) > 0 {
		return mains[0]
	}
	if bodies := findElements(doc, func(n *html.Node) bool {
		return strings.EqualFold(n.Data, "body")
	}); len(bodies) > 0 {
		return bodies[0]
	}
	return doc
}

func isSkippedWikiruTag(tag string) bool {
	switch tag {
	case "script", "style", "noscript", "svg", "ins",
		"input", "textarea", "button", "select", "option", "iframe":
		return true
	default:
		return false
	}
}

func isBlockWikiruTag(tag string) bool {
	switch tag {
	case "p", "li", "pre", "div", "section", "article", "blockquote",
		"ul", "ol", "dl", "dt", "dd", "header", "footer", "hr", "form", "fieldset":
		return true
	default:
		return false
	}
}

func headingLevel(tag string) int {
	if len(tag) == 2 && tag[0] == 'h' && tag[1] >= '1' && tag[1] <= '6' {
		return int(tag[1] - '0')
	}
	return 0
}

func hasAttr(n *html.Node, key string) bool {
	for _, a := range n.Attr {
		if strings.EqualFold(a.Key, key) {
			return true
		}
	}
	return false
}

func isHiddenElement(n *html.Node) bool {
	if hasAttr(n, "hidden") {
		return true
	}
	style := getAttr(n, "style")
	if style == "" {
		return false
	}
	for _, decl := range strings.Split(style, ";") {
		k, v, ok := strings.Cut(decl, ":")
		if !ok {
			continue
		}
		if strings.EqualFold(strings.TrimSpace(k), "display") {
			val := strings.ToLower(strings.TrimSpace(v))
			val = strings.TrimSpace(strings.TrimSuffix(val, "!important"))
			if val == "none" {
				return true
			}
		}
	}
	return false
}

func visibleInlineText(root *html.Node) string {
	var b strings.Builder
	var walk func(*html.Node)
	walk = func(n *html.Node) {
		switch n.Type {
		case html.TextNode:
			b.WriteString(n.Data)
			return
		case html.ElementNode:
			tag := strings.ToLower(n.Data)
			if isSkippedWikiruTag(tag) || isHiddenElement(n) {
				return
			}
			if tag == "br" {
				b.WriteByte(' ')
				return
			}
			isBlock := isBlockWikiruTag(tag)
			if isBlock && b.Len() > 0 {
				b.WriteByte(' ')
			}
			for c := n.FirstChild; c != nil; c = c.NextSibling {
				walk(c)
			}
			if isBlock {
				b.WriteByte(' ')
			}
			return
		}
		for c := n.FirstChild; c != nil; c = c.NextSibling {
			walk(c)
		}
	}
	walk(root)
	return strings.Join(strings.Fields(b.String()), " ")
}

func renderWikiruTableLines(table *html.Node) []string {
	var rows [][]string
	var walkRows func(*html.Node)
	walkRows = func(n *html.Node) {
		if n.Type == html.ElementNode {
			tag := strings.ToLower(n.Data)
			if isSkippedWikiruTag(tag) || isHiddenElement(n) {
				return
			}
			if tag == "tr" {
				var row []string
				hasAny := false
				for c := n.FirstChild; c != nil; c = c.NextSibling {
					if c.Type == html.ElementNode {
						ct := strings.ToLower(c.Data)
						if (ct == "th" || ct == "td") && !isHiddenElement(c) {
							t := visibleInlineText(c)
							if t != "" {
								hasAny = true
							}
							row = append(row, t)
						}
					}
				}
				if hasAny {
					rows = append(rows, row)
				}
				return
			}
		}
		for c := n.FirstChild; c != nil; c = c.NextSibling {
			walkRows(c)
		}
	}
	walkRows(table)

	lines := make([]string, 0, len(rows))
	for _, row := range rows {
		if len(row) == 1 {
			lines = append(lines, row[0])
		} else {
			lines = append(lines, "| "+strings.Join(row, " | ")+" |")
		}
	}
	return lines
}
