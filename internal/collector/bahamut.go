package collector

import (
	"context"
	"fmt"
	"log/slog"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"

	"golang.org/x/net/html"

	"github.com/UnderLotus/reverse1999-code-bot/internal/config"
	"github.com/UnderLotus/reverse1999-code-bot/internal/domain"
	"github.com/UnderLotus/reverse1999-code-bot/internal/store"
)

const (
	BahamutCoOriginURL     = "https://forum.gamer.com.tw/Co.php?bsn=75028&sn=13937&subbsn=11&bPage=0"
	BahamutCanonicalURL    = "https://forum.gamer.com.tw/Co.php?bsn=75028&sn=13937"
	BahamutThreadTitle     = "兌換碼集中串"
	bahamutFirstSectionID  = "post_13937"
	bahamutFirstArticleID  = "cf13937"
)

var (
	bahamutOrderedServers = []string{"TW", "JP", "GL"}
	bahamutAnchorPatterns = map[string]*regexp.Regexp{
		"TW": makeFlexAnchor("台服更新日"),
		"JP": makeFlexAnchor("日服更新日"),
		"GL": makeFlexAnchor("國際服更新日"),
	}
	reBahamutTitleDates = regexp.MustCompile(
		`更新日[：:]\s*台[-－](\d{1,2})/(\d{1,2})。?` +
			`日[-－](\d{1,2})/(\d{1,2})。?` +
			`國際[-－](\d{1,2})/(\d{1,2})`,
	)
)

func makeFlexAnchor(chars string) *regexp.Regexp {
	var b strings.Builder
	for _, r := range chars {
		b.WriteString(regexp.QuoteMeta(string(r)))
		b.WriteString(`[\s\n]*`)
	}
	return regexp.MustCompile(b.String())
}

type BahamutCollector struct {
	client          *http.Client
	retry           RetryPolicy
	provider        string
	threadURL       string
	jinaBaseURL     string
	jinaMaxBytes    int64
	snippetMaxRunes int
	excerptMaxRunes int
	uaIdx           int
	now             func() time.Time
}

func NewBahamutCollector(cfg *config.Config) *BahamutCollector {
	return &BahamutCollector{
		client:          NewHTTPClient(cfg.BahamutRequestTimeout),
		retry:           RetryPolicy{MaxAttempts: cfg.WebRetryMaxAttempts, Backoff: cfg.WebRetryBackoff},
		provider:        cfg.BahamutFetchProvider,
		threadURL:       cfg.BahamutThreadURL,
		jinaBaseURL:     cfg.BahamutJinaReaderBaseURL,
		jinaMaxBytes:    cfg.BahamutJinaMaxBodyBytes,
		snippetMaxRunes: cfg.CheckpointSnippetMaxRune,
		excerptMaxRunes: cfg.RawPayloadExcerptMaxRune,
		now:             func() time.Time { return time.Now().UTC() },
	}
}

func (c *BahamutCollector) nextUA() string {
	ua := defaultUserAgents[c.uaIdx%len(defaultUserAgents)]
	c.uaIdx++
	return ua
}

func (c *BahamutCollector) Fetch(ctx context.Context, cp *store.BahamutCheckpoint) ([]domain.RawPost, *store.BahamutCheckpoint, error) {
	if cp != nil && cp.Corrupted {
		return nil, nil, fmt.Errorf("bahamut checkpoint corrupted: %s", cp.CorruptedReason)
	}

	var (
		posts       []domain.RawPost
		slot        store.BahamutSlot
		transport   string
		fallbackErr error
	)

	fetchDirect := func() ([]domain.RawPost, store.BahamutSlot, error) {
		rawHTML, err := c.fetchDirectHTML(ctx)
		if err != nil {
			return nil, store.BahamutSlot{}, err
		}
		return c.ParseDirectThreadHTML(rawHTML)
	}

	switch c.provider {
	case "jina_reader":
		rawHTML, fetchedAt, status, err := c.fetchCoHTMLViaJina(ctx)
		if err == nil {
			posts, slot, err = c.ParseCoHTML(rawHTML, fetchedAt, status)
		}
		if err == nil {
			transport = "jina"
		} else {
			fallbackErr = err
			slog.Warn("bahamut jina fetch failed; falling back to direct html", "err", err)
			posts, slot, err = fetchDirect()
			if err != nil {
				return nil, nil, fmt.Errorf("bahamut jina (%v) and direct fallback failed: %w", fallbackErr, err)
			}
			transport = "direct"
		}
	case "desktop_html":
		var err error
		posts, slot, err = fetchDirect()
		if err != nil {
			return nil, nil, err
		}
		transport = "direct"
	default:
		return nil, nil, fmt.Errorf("unsupported bahamut provider %q", c.provider)
	}

	if len(posts) == 0 || slot.LastSeenTextSHA256 == "" {
		return nil, nil, fmt.Errorf("bahamut main floor could not be parsed")
	}

	slot.Transport = transport
	if slot.ObservedAt == "" {
		slot.ObservedAt = slot.FetchedAt
	}
	update := store.BuildBahamutCheckpointUpdate(cp, transport, slot)

	if cp.SlotSHA(transport) == slot.LastSeenTextSHA256 {
		if !cp.IsV2() {
			slog.Info("bahamut checkpoint migrated to v2 (unchanged)", "transport", transport, "sha", slot.LastSeenTextSHA256[:12])
			return nil, &update, nil
		}
		slog.Info("bahamut unchanged", "transport", transport, "sha", slot.LastSeenTextSHA256[:12])
		return nil, nil, nil
	}

	slog.Info("bahamut changed", "transport", transport, "sha", slot.LastSeenTextSHA256[:12], "posts", len(posts))
	return posts, &update, nil
}

func (c *BahamutCollector) fetchCoHTMLViaJina(ctx context.Context) ([]byte, string, int, error) {
	url := strings.TrimRight(c.jinaBaseURL, "/") + "/" + BahamutCoOriginURL
	headers := map[string]string{
		"Accept":         "text/html",
		"X-No-Cache":     "true",
		"X-Respond-With": "html",
		"X-Robots-Txt":   "Googlebot",
		"X-Engine":       "auto",
		"Connection":     "close",
	}

	type result struct {
		body      []byte
		fetchedAt string
		status    int
	}
	res, err := FetchWithRetry(ctx, c.retry, "bahamut_jina_co_html", func(ctx context.Context) (result, error) {
		body, status, err := FetchBoundedGET(ctx, c.client, url, headers, c.jinaMaxBytes, "bahamut_jina_co_html")
		if err != nil {
			return result{}, err
		}
		if strings.TrimSpace(string(body)) == "" {
			return result{}, &ReaderError{Reason: "reader_empty_response"}
		}
		return result{
			body:      body,
			fetchedAt: c.now().Format(time.RFC3339),
			status:    status,
		}, nil
	})
	return res.body, res.fetchedAt, res.status, err
}

func (c *BahamutCollector) fetchDirectHTML(ctx context.Context) ([]byte, error) {
	ua := c.nextUA()
	headers := map[string]string{
		"User-Agent":      ua,
		"Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
		"Accept":          "text/html,application/xhtml+xml",
		"Connection":      "close",
	}
	return FetchWithRetry(ctx, c.retry, "bahamut_thread", func(ctx context.Context) ([]byte, error) {
		body, _, err := FetchBoundedGET(ctx, c.client, BahamutCoOriginURL, headers, 4*1024*1024, "bahamut_thread")
		return body, err
	})
}

func (c *BahamutCollector) ParseCoHTML(rawHTML []byte, fetchedAt string, httpStatus int) ([]domain.RawPost, store.BahamutSlot, error) {
	doc, err := html.Parse(strings.NewReader(string(rawHTML)))
	if err != nil {
		return nil, store.BahamutSlot{}, &ReaderError{Reason: fmt.Sprintf("reader_parse_error:%v", err)}
	}

	title := extractTitle(doc)
	if !strings.Contains(title, BahamutThreadTitle) {
		return nil, store.BahamutSlot{}, &ReaderError{Reason: "reader_identity:title_mismatch"}
	}

	canonicals := extractCanonicalLinks(doc)
	if len(canonicals) != 1 || canonicals[0] != BahamutCanonicalURL {
		return nil, store.BahamutSlot{}, &ReaderError{Reason: "reader_identity:canonical_missing_or_ambiguous"}
	}

	sections := findElements(doc, func(n *html.Node) bool {
		return n.Data == "section" && getAttr(n, "id") == bahamutFirstSectionID
	})
	articles := findElements(doc, func(n *html.Node) bool {
		return n.Data == "article" && getAttr(n, "id") == bahamutFirstArticleID
	})
	allCF := findElements(doc, func(n *html.Node) bool {
		return n.Data == "article" && strings.HasPrefix(getAttr(n, "id"), "cf")
	})

	if len(sections) != 1 || len(articles) != 1 || len(allCF) != 1 || getAttr(allCF[0], "id") != bahamutFirstArticleID {
		return nil, store.BahamutSlot{}, &ReaderError{Reason: "reader_identity:dom_identity_mismatch"}
	}
	if !isDescendant(sections[0], articles[0]) {
		return nil, store.BahamutSlot{}, &ReaderError{Reason: "reader_identity:article_outside_section"}
	}

	article := articles[0]
	nlText := renderBahamutHTMLText(article)
	compact := compactNodeText(article)
	if compact == "" {
		return nil, store.BahamutSlot{}, &ReaderError{Reason: "reader_empty_content"}
	}

	updateDates, err := parseServerUpdateDates(title, fetchedAt)
	if err != nil {
		return nil, store.BahamutSlot{}, err
	}

	rawSHA := sha256Hex(compact)
	posts, warnings := SplitBahamutSections(nlText, rawSHA)
	if len(warnings) > 0 || !serversMatchOrder(posts, bahamutOrderedServers) {
		return nil, store.BahamutSlot{}, &ReaderError{
			Reason: "reader_sections_invalid:" + strings.Join(warnings, ","),
		}
	}

	for i := range posts {
		posts[i].URL = BahamutCanonicalURL
		posts[i].Account = title
		posts[i].CreatedAt = fetchedAt
		posts[i].RawPayloadSHA256 = rawSHA
		posts[i].RawPayloadExcerpt = domain.TruncateRunes(compact, c.excerptMaxRunes)
		posts[i].RawSourceKind = "bahamut_jina_co_html"
	}

	slot := store.BahamutSlot{
		LastSeenTextSHA256:  rawSHA,
		LastSeenCreatedAt:   fetchedAt,
		LastSeenURL:         BahamutCanonicalURL,
		LastSeenTextSnippet: domain.TruncateRunes(compact, c.snippetMaxRunes),
		FetchedAt:           fetchedAt,
		ObservedAt:          fetchedAt,
		HTTPStatus:          httpStatus,
		Title:               title,
		CanonicalURL:        BahamutCanonicalURL,
		ServerUpdateDates:   updateDates,
		RawSourceKind:       "bahamut_jina_co_html",
	}
	return posts, slot, nil
}

func (c *BahamutCollector) ParseDirectThreadHTML(rawHTML []byte) ([]domain.RawPost, store.BahamutSlot, error) {
	doc, err := html.Parse(strings.NewReader(string(rawHTML)))
	if err != nil {
		return nil, store.BahamutSlot{}, fmt.Errorf("parse bahamut direct html: %w", err)
	}

	bodies := findElements(doc, func(n *html.Node) bool {
		return n.Data == "div" && hasClass(n, "c-post__body")
	})
	if len(bodies) == 0 {
		return nil, store.BahamutSlot{}, fmt.Errorf("bahamut direct html missing c-post__body")
	}

	body := bodies[0]
	compact := compactNodeText(body)
	if len([]rune(compact)) < 10 {
		return nil, store.BahamutSlot{}, fmt.Errorf("bahamut direct html body too short")
	}

	nlText := renderBahamutHTMLText(body)
	headers := findElements(doc, func(n *html.Node) bool {
		return n.Data == "div" && hasClass(n, "c-post__header")
	})
	var header *html.Node
	if len(headers) > 0 {
		header = headers[0]
	}
	createdAt := extractBahamutCreatedAt(header, c.now())
	parentSHA := sha256Hex(compact)

	posts, warnings := SplitBahamutSections(nlText, parentSHA)
	for _, w := range warnings {
		slog.Warn("bahamut direct section split warning", "warning", w)
	}

	hasImage := len(findElements(body, func(n *html.Node) bool { return n.Data == "img" })) > 0
	for i := range posts {
		posts[i].URL = c.threadURL
		posts[i].Account = BahamutThreadTitle
		posts[i].CreatedAt = createdAt
		posts[i].HasImage = hasImage
		posts[i].RawPayloadSHA256 = parentSHA
		posts[i].RawPayloadExcerpt = domain.TruncateRunes(compact, c.excerptMaxRunes)
		posts[i].RawSourceKind = "bahamut_html"
	}

	var allText strings.Builder
	for _, p := range posts {
		allText.WriteString(p.Text)
	}
	slot := store.BahamutSlot{
		LastSeenTextSHA256:  parentSHA,
		LastSeenCreatedAt:   createdAt,
		LastSeenURL:         c.threadURL,
		LastSeenTextSnippet: domain.TruncateRunes(allText.String(), c.snippetMaxRunes),
		FetchedAt:           createdAt,
		ObservedAt:          createdAt,
		HTTPStatus:          http.StatusOK,
		CanonicalURL:        c.threadURL,
		RawSourceKind:       "bahamut_html",
	}
	return posts, slot, nil
}

func SplitBahamutSections(nlText, parentHash string) ([]domain.RawPost, []string) {
	var warnings []string
	positions := make(map[string][2]int)

	for _, srv := range bahamutOrderedServers {
		matches := bahamutAnchorPatterns[srv].FindAllStringIndex(nlText, -1)
		if len(matches) == 0 {
			warnings = append(warnings, "anchor_not_found:"+srv)
			continue
		}
		if len(matches) != 1 {
			warnings = append(warnings, "duplicate_anchor:"+srv)
			warnings = append(warnings, fmt.Sprintf("fallback_full_post:duplicate_anchor=%s,matches=%d", srv, len(matches)))
			return []domain.RawPost{{
				ID:       fmt.Sprintf("bh_%s_fallback", parentHash[:12]),
				Server:   "TW",
				Platform: domain.PlatformBahamut,
				Text:     nlText,
			}}, warnings
		}
		positions[srv] = [2]int{matches[0][0], matches[0][1]}
	}

	inOrder := len(positions) == len(bahamutOrderedServers) &&
		positions["TW"][1] <= positions["JP"][0] &&
		positions["JP"][1] <= positions["GL"][0]

	if !inOrder {
		warnings = append(warnings, "fallback_full_post:incomplete_or_out_of_order")
		return []domain.RawPost{{
			ID:       fmt.Sprintf("bh_%s_fallback", parentHash[:12]),
			Server:   "TW",
			Platform: domain.PlatformBahamut,
			Text:     nlText,
		}}, warnings
	}

	var out []domain.RawPost
	for i, srv := range bahamutOrderedServers {
		start := positions[srv][1]
		end := len(nlText)
		if i+1 < len(bahamutOrderedServers) {
			end = positions[bahamutOrderedServers[i+1]][0]
		}
		secText := strings.TrimSpace(nlText[start:end])
		if secText == "" {
			warnings = append(warnings, "empty_section:"+srv)
			continue
		}
		out = append(out, domain.RawPost{
			ID:       fmt.Sprintf("bh_%s_%s", parentHash[:12], strings.ToLower(srv)),
			Server:   srv,
			Platform: domain.PlatformBahamut,
			Text:     secText,
		})
	}
	return out, warnings
}

func serversMatchOrder(posts []domain.RawPost, expected []string) bool {
	if len(posts) != len(expected) {
		return false
	}
	for i, srv := range expected {
		if posts[i].Server != srv {
			return false
		}
	}
	return true
}

func parseServerUpdateDates(title, fetchedAt string) (map[string]string, error) {
	m := reBahamutTitleDates.FindStringSubmatch(title)
	if len(m) != 7 {
		return nil, &ReaderError{Reason: "reader_identity:title_update_dates_missing"}
	}
	fetchedTime, err := time.Parse(time.RFC3339, fetchedAt)
	if err != nil {
		fetchedTime, err = time.Parse(time.RFC3339Nano, fetchedAt)
		if err != nil {
			return nil, &ReaderError{Reason: fmt.Sprintf("reader_identity:title_update_dates_invalid:%v", err)}
		}
	}
	fetchedDate := time.Date(fetchedTime.Year(), fetchedTime.Month(), fetchedTime.Day(), 0, 0, 0, 0, time.UTC)

	resolve := func(mStr, dStr string) (string, error) {
		month, err1 := strconv.Atoi(mStr)
		day, err2 := strconv.Atoi(dStr)
		if err1 != nil || err2 != nil {
			return "", fmt.Errorf("invalid month/day %s/%s", mStr, dStr)
		}
		cand := time.Date(fetchedDate.Year(), time.Month(month), day, 0, 0, 0, 0, time.UTC)
		if int(cand.Month()) != month || cand.Day() != day {
			return "", fmt.Errorf("invalid calendar date %d-%d-%d", fetchedDate.Year(), month, day)
		}
		if cand.After(fetchedDate) {
			cand = time.Date(fetchedDate.Year()-1, time.Month(month), day, 0, 0, 0, 0, time.UTC)
		}
		return cand.Format("2006-01-02"), nil
	}

	tw, err := resolve(m[1], m[2])
	if err != nil {
		return nil, &ReaderError{Reason: "reader_identity:title_update_dates_invalid:" + err.Error()}
	}
	jp, err := resolve(m[3], m[4])
	if err != nil {
		return nil, &ReaderError{Reason: "reader_identity:title_update_dates_invalid:" + err.Error()}
	}
	gl, err := resolve(m[5], m[6])
	if err != nil {
		return nil, &ReaderError{Reason: "reader_identity:title_update_dates_invalid:" + err.Error()}
	}
	return map[string]string{"TW": tw, "JP": jp, "GL": gl}, nil
}

// ── HTML DOM & table rendering helpers ───────────────────────────────────────

func renderBahamutHTMLText(root *html.Node) string {
	hasTable := len(findElements(root, func(n *html.Node) bool { return n.Data == "table" })) > 0
	if !hasTable {
		return newlineNodeText(root)
	}
	var lines []string
	var walk func(*html.Node)
	walk = func(n *html.Node) {
		switch n.Type {
		case html.TextNode:
			if t := strings.TrimSpace(n.Data); t != "" {
				lines = append(lines, t)
			}
			return
		case html.ElementNode:
			switch strings.ToLower(n.Data) {
			case "script", "style", "noscript":
				return
			case "table":
				lines = append(lines, renderBahamutTableLines(n)...)
				return
			}
		}
		for c := n.FirstChild; c != nil; c = c.NextSibling {
			walk(c)
		}
	}
	walk(root)
	return strings.Join(lines, "\n")
}

func renderBahamutTableLines(table *html.Node) []string {
	trs := findElements(table, func(n *html.Node) bool { return n.Data == "tr" })
	var rows [][]string
	for _, tr := range trs {
		var cells []*html.Node
		for c := tr.FirstChild; c != nil; c = c.NextSibling {
			if c.Type == html.ElementNode && (c.Data == "th" || c.Data == "td") {
				cells = append(cells, c)
			}
		}
		if len(cells) == 0 {
			cells = findElements(tr, func(n *html.Node) bool { return n.Data == "th" || n.Data == "td" })
		}
		var row []string
		hasAny := false
		for _, cell := range cells {
			t := htmlCellText(cell)
			if t != "" {
				hasAny = true
			}
			row = append(row, t)
		}
		if hasAny {
			rows = append(rows, row)
		}
	}
	if len(rows) == 0 {
		return nil
	}

	var lines []string
	startIdx := 0
	if len(rows) >= 2 && len(rows[0]) == 1 && len(rows[1]) >= 2 && rows[1][0] == "" && rows[1][1] == "更新日" {
		lines = append(lines, rows[0][0]+"更新日")
		lines = append(lines, "| "+strings.Join(rows[1], " | ")+" |")
		startIdx = 2
	}
	for _, row := range rows[startIdx:] {
		if len(row) == 1 {
			lines = append(lines, row[0])
		} else {
			lines = append(lines, "| "+strings.Join(row, " | ")+" |")
		}
	}
	return lines
}

func htmlCellText(cell *html.Node) string {
	var parts []string
	var walk func(*html.Node)
	walk = func(n *html.Node) {
		switch n.Type {
		case html.TextNode:
			parts = append(parts, n.Data)
			return
		case html.ElementNode:
			name := strings.ToLower(n.Data)
			switch name {
			case "script", "style", "noscript":
				return
			case "br":
				parts = append(parts, " ")
				return
			}
			isBlock := name == "div" || name == "p" || name == "li" || name == "tr"
			if isBlock && len(parts) > 0 {
				parts = append(parts, " ")
			}
			for c := n.FirstChild; c != nil; c = c.NextSibling {
				walk(c)
			}
			if isBlock {
				parts = append(parts, " ")
			}
			return
		}
		for c := n.FirstChild; c != nil; c = c.NextSibling {
			walk(c)
		}
	}
	walk(cell)
	return strings.Join(strings.Fields(strings.Join(parts, "")), " ")
}

func compactNodeText(root *html.Node) string {
	var b strings.Builder
	var walk func(*html.Node)
	walk = func(n *html.Node) {
		if n.Type == html.ElementNode {
			switch strings.ToLower(n.Data) {
			case "script", "style", "noscript":
				return
			}
		}
		if n.Type == html.TextNode {
			if t := strings.TrimSpace(n.Data); t != "" {
				b.WriteString(t)
			}
		}
		for c := n.FirstChild; c != nil; c = c.NextSibling {
			walk(c)
		}
	}
	walk(root)
	return b.String()
}

func newlineNodeText(root *html.Node) string {
	var lines []string
	var walk func(*html.Node)
	walk = func(n *html.Node) {
		if n.Type == html.ElementNode {
			switch strings.ToLower(n.Data) {
			case "script", "style", "noscript":
				return
			}
		}
		if n.Type == html.TextNode {
			if t := strings.TrimSpace(n.Data); t != "" {
				lines = append(lines, t)
			}
		}
		for c := n.FirstChild; c != nil; c = c.NextSibling {
			walk(c)
		}
	}
	walk(root)
	return strings.Join(lines, "\n")
}

func extractTitle(doc *html.Node) string {
	titles := findElements(doc, func(n *html.Node) bool { return n.Data == "title" })
	if len(titles) == 0 {
		return ""
	}
	return htmlCellText(titles[0])
}

func extractCanonicalLinks(doc *html.Node) []string {
	links := findElements(doc, func(n *html.Node) bool {
		if n.Data != "link" {
			return false
		}
		for _, tok := range strings.Fields(strings.ToLower(getAttr(n, "rel"))) {
			if tok == "canonical" {
				return true
			}
		}
		return false
	})
	var out []string
	for _, l := range links {
		if href := getAttr(l, "href"); href != "" {
			out = append(out, href)
		}
	}
	return out
}

func extractBahamutCreatedAt(header *html.Node, fallback time.Time) string {
	if header != nil {
		links := findElements(header, func(n *html.Node) bool {
			return n.Data == "a" && hasClass(n, "edittime")
		})
		if len(links) > 0 {
			if mtime := getAttr(links[0], "data-mtime"); mtime != "" {
				if t, err := time.Parse("2006-01-02 15:04:05", mtime); err == nil {
					return t.UTC().Format(time.RFC3339)
				}
			}
		}
	}
	return fallback.UTC().Format(time.RFC3339)
}

func findElements(root *html.Node, pred func(*html.Node) bool) []*html.Node {
	var out []*html.Node
	var walk func(*html.Node)
	walk = func(n *html.Node) {
		if n.Type == html.ElementNode && pred(n) {
			out = append(out, n)
		}
		for c := n.FirstChild; c != nil; c = c.NextSibling {
			walk(c)
		}
	}
	walk(root)
	return out
}

func isDescendant(ancestor, target *html.Node) bool {
	for cur := target.Parent; cur != nil; cur = cur.Parent {
		if cur == ancestor {
			return true
		}
	}
	return false
}

func getAttr(n *html.Node, key string) string {
	for _, a := range n.Attr {
		if strings.EqualFold(a.Key, key) {
			return a.Val
		}
	}
	return ""
}

func hasClass(n *html.Node, className string) bool {
	for _, c := range strings.Fields(getAttr(n, "class")) {
		if c == className {
			return true
		}
	}
	return false
}
