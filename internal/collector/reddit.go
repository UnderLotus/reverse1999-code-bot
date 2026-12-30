package collector

import (
	"context"
	"encoding/json"
	"encoding/xml"
	"fmt"
	"log/slog"
	"net/http"
	"regexp"
	"sort"
	"strings"
	"time"

	"github.com/UnderLotus/reverse1999-code-bot/internal/config"
	"github.com/UnderLotus/reverse1999-code-bot/internal/domain"
	"github.com/UnderLotus/reverse1999-code-bot/internal/store"
)

const (
	RedditAccount    = "Reddit_GL"
	redditMaxSeenIDs = 120
)

var (
	reWSCollapse = regexp.MustCompile(`[ \t]+`)
)

type redditParsedPost struct {
	post     domain.RawPost
	entryKey string
	parsedDT time.Time
	hasDT    bool
}

type arcticShiftEnvelope struct {
	Data []json.RawMessage `json:"data"`
}

type arcticShiftItem struct {
	ID                string  `json:"id"`
	Title             string  `json:"title"`
	Selftext          string  `json:"selftext"`
	LinkFlairText     string  `json:"link_flair_text"`
	Permalink         string  `json:"permalink"`
	URL               string  `json:"url"`
	CreatedUTC        float64 `json:"created_utc"`
	RemovedByCategory any     `json:"removed_by_category"`
}

type atomFeed struct {
	XMLName xml.Name    `xml:"feed"`
	Entries []atomEntry `xml:"entry"`
}

type atomEntry struct {
	ID         string         `xml:"id"`
	Title      string         `xml:"title"`
	Links      []atomLink     `xml:"link"`
	Updated    string         `xml:"updated"`
	Published  string         `xml:"published"`
	Categories []atomCategory `xml:"category"`
	Content    string         `xml:"content"`
}

type atomLink struct {
	Href string `xml:"href,attr"`
	Rel  string `xml:"rel,attr"`
}

type atomCategory struct {
	Label string `xml:"label,attr"`
	Term  string `xml:"term,attr"`
}

type RedditCollector struct {
	client          *http.Client
	retry           RetryPolicy
	feedURLs        []string
	coldStartLimit  int
	userAgent       string
	snippetMaxRunes int
	excerptMaxRunes int
	now             func() time.Time
}

func NewRedditCollector(cfg *config.Config) *RedditCollector {
	return &RedditCollector{
		client:          NewHTTPClient(cfg.RedditRequestTimeout),
		retry:           RetryPolicy{MaxAttempts: cfg.WebRetryMaxAttempts, Backoff: cfg.WebRetryBackoff},
		feedURLs:        append([]string(nil), cfg.RedditFeedURLs...),
		coldStartLimit:  cfg.RedditColdStartLimit,
		userAgent:       cfg.RedditUserAgent,
		snippetMaxRunes: cfg.CheckpointSnippetMaxRune,
		excerptMaxRunes: cfg.RawPayloadExcerptMaxRune,
		now:             func() time.Time { return time.Now().UTC() },
	}
}

func ParseRedditFeed(payload, feedURL string, excerptMaxRunes int, now time.Time) ([]redditParsedPost, error) {
	trimmed := strings.TrimLeft(payload, " \t\r\n")
	switch {
	case strings.HasPrefix(trimmed, "{"):
		return parseArcticShiftJSON(payload, feedURL, excerptMaxRunes, now)
	case strings.HasPrefix(trimmed, "<"):
		return parseRedditAtomXML(payload, feedURL, excerptMaxRunes, now)
	default:
		return nil, fmt.Errorf("unsupported reddit feed payload (expected JSON or Atom XML)")
	}
}

func parseArcticShiftJSON(payload, feedURL string, excerptMaxRunes int, now time.Time) ([]redditParsedPost, error) {
	var env arcticShiftEnvelope
	if err := json.Unmarshal([]byte(payload), &env); err != nil {
		return nil, fmt.Errorf("parse arctic shift json: %w", err)
	}
	if env.Data == nil {
		return nil, fmt.Errorf("arctic shift json missing 'data' array")
	}

	var out []redditParsedPost
	for _, raw := range env.Data {
		var item arcticShiftItem
		if err := json.Unmarshal(raw, &item); err != nil {
			continue
		}
		if item.RemovedByCategory != nil && item.RemovedByCategory != "" {
			continue
		}
		subID := strings.TrimSpace(item.ID)
		rawID := ""
		if subID != "" {
			rawID = "t3_" + subID
		}
		title := strings.TrimSpace(item.Title)
		selftext := strings.TrimSpace(item.Selftext)
		if strings.EqualFold(selftext, "[removed]") || strings.EqualFold(selftext, "[deleted]") {
			selftext = ""
		}
		flair := strings.TrimSpace(item.LinkFlairText)
		permalink := strings.TrimSpace(item.Permalink)
		link := ""
		switch {
		case strings.HasPrefix(permalink, "/"):
			link = "https://www.reddit.com" + permalink
		case strings.HasPrefix(permalink, "http://"), strings.HasPrefix(permalink, "https://"):
			link = permalink
		default:
			link = strings.TrimSpace(item.URL)
			if link == "" {
				link = feedURL
			}
		}

		var parsedDT time.Time
		hasDT := false
		if item.CreatedUTC > 0 {
			parsedDT = time.Unix(int64(item.CreatedUTC), 0).UTC()
			hasDT = true
		}
		createdISO := now.UTC().Format(time.RFC3339)
		if hasDT {
			createdISO = parsedDT.Format(time.RFC3339)
		}

		var parts []string
		if flair != "" {
			parts = append(parts, fmt.Sprintf("[Tags: %s]", flair))
		}
		if title != "" {
			parts = append(parts, "Title: "+title)
		}
		if selftext != "" && !strings.EqualFold(selftext, title) {
			parts = append(parts, selftext)
		}
		fullText := strings.TrimSpace(strings.Join(parts, "\n"))
		if fullText == "" {
			continue
		}

		entryKey, postID := redditEntryIdentity(rawID, link, title, createdISO)
		rawMeta, _ := json.Marshal(map[string]string{
			"id": subID, "title": title, "selftext": selftext, "flair": flair, "permalink": permalink,
		})
		rawStr := string(rawMeta)

		out = append(out, redditParsedPost{
			post: domain.RawPost{
				ID:                postID,
				Server:            "GL",
				Account:           RedditAccount,
				Platform:          domain.PlatformReddit,
				Text:              fullText,
				CreatedAt:         createdISO,
				URL:               link,
				RawPayloadSHA256:  sha256Hex(rawStr),
				RawPayloadExcerpt: domain.TruncateRunes(rawStr, excerptMaxRunes),
				RawSourceKind:     "reddit_arctic_shift_json",
			},
			entryKey: entryKey,
			parsedDT: parsedDT,
			hasDT:    hasDT,
		})
	}
	sortRedditPosts(out)
	return out, nil
}

func parseRedditAtomXML(payload, feedURL string, excerptMaxRunes int, now time.Time) ([]redditParsedPost, error) {
	var feed atomFeed
	if err := xml.Unmarshal([]byte(payload), &feed); err != nil {
		return nil, fmt.Errorf("parse reddit atom xml: %w", err)
	}
	if feed.XMLName.Local != "feed" {
		return nil, fmt.Errorf("expected Atom <feed> root element, got <%s>", feed.XMLName.Local)
	}
	if feed.XMLName.Space != "" && feed.XMLName.Space != "http://www.w3.org/2005/Atom" {
		return nil, fmt.Errorf("unexpected Atom namespace %q", feed.XMLName.Space)
	}

	var out []redditParsedPost
	for _, entry := range feed.Entries {
		rawID := strings.TrimSpace(entry.ID)
		title := strings.TrimSpace(entry.Title)
		link := ""
		for _, l := range entry.Links {
			href := strings.TrimSpace(l.Href)
			if href == "" {
				continue
			}
			rel := strings.ToLower(strings.TrimSpace(l.Rel))
			if rel == "" || rel == "alternate" {
				link = href
				break
			}
			if link == "" {
				link = href
			}
		}
		if link == "" {
			link = feedURL
		}

		createdRaw := strings.TrimSpace(entry.Published)
		updatedRaw := strings.TrimSpace(entry.Updated)
		if createdRaw == "" {
			createdRaw = updatedRaw
		}
		if updatedRaw == "" {
			updatedRaw = createdRaw
		}

		var tags []string
		seenTag := make(map[string]struct{})
		for _, cat := range entry.Categories {
			label := strings.TrimSpace(cat.Label)
			if label == "" {
				label = strings.TrimSpace(cat.Term)
			}
			if label != "" {
				if _, dup := seenTag[label]; !dup {
					seenTag[label] = struct{}{}
					tags = append(tags, label)
				}
			}
		}

		bodyText := cleanRedditAtomHTML(entry.Content)
		var parts []string
		if len(tags) > 0 {
			parts = append(parts, fmt.Sprintf("[Tags: %s]", strings.Join(tags, ", ")))
		}
		if title != "" {
			parts = append(parts, "Title: "+title)
		}
		if bodyText != "" {
			parts = append(parts, bodyText)
		}
		fullText := strings.TrimSpace(strings.Join(parts, "\n"))
		if fullText == "" {
			continue
		}

		entryKey, postID := redditEntryIdentity(rawID, link, title, updatedRaw)
		parsedDT, hasDT := parseAtomTime(createdRaw)
		if !hasDT {
			parsedDT, hasDT = parseAtomTime(updatedRaw)
		}
		createdAt := createdRaw
		if createdAt == "" {
			createdAt = now.UTC().Format(time.RFC3339)
		}

		rawPayload := entry.Content
		if rawPayload == "" {
			rawPayload = title
		}

		out = append(out, redditParsedPost{
			post: domain.RawPost{
				ID:                postID,
				Server:            "GL",
				Account:           RedditAccount,
				Platform:          domain.PlatformReddit,
				Text:              fullText,
				CreatedAt:         createdAt,
				URL:               link,
				RawPayloadSHA256:  sha256Hex(rawPayload),
				RawPayloadExcerpt: domain.TruncateRunes(rawPayload, excerptMaxRunes),
				RawSourceKind:     "reddit_atom_rss",
			},
			entryKey: entryKey,
			parsedDT: parsedDT,
			hasDT:    hasDT,
		})
	}
	sortRedditPosts(out)
	return out, nil
}

func cleanRedditAtomHTML(rawHTML string) string {
	if rawHTML == "" {
		return ""
	}
	text := HTMLToReadableText(rawHTML)
	var lines []string
	for _, line := range strings.Split(text, "\n") {
		cleaned := strings.TrimSpace(reWSCollapse.ReplaceAllString(line, " "))
		if cleaned == "" || cleaned == "[link]" || cleaned == "[comments]" || cleaned == "submitted by" {
			continue
		}
		lines = append(lines, cleaned)
	}
	return strings.TrimSpace(strings.Join(lines, "\n"))
}

func parseAtomTime(raw string) (time.Time, bool) {
	if raw == "" {
		return time.Time{}, false
	}
	if t, err := time.Parse(time.RFC3339Nano, raw); err == nil {
		return t.UTC(), true
	}
	if t, err := time.Parse(time.RFC3339, raw); err == nil {
		return t.UTC(), true
	}
	return time.Time{}, false
}

func redditEntryIdentity(entryID, link, title, updated string) (string, string) {
	rawKey := strings.TrimSpace(entryID)
	if rawKey == "" {
		rawKey = strings.TrimSpace(link)
	}
	if rawKey == "" {
		rawKey = strings.TrimSpace(title + "|" + updated)
	}
	return rawKey, "rd_" + sha256Hex(rawKey)[:16]
}

func sortRedditPosts(items []redditParsedPost) {
	sort.SliceStable(items, func(i, j int) bool {
		if !items[i].hasDT && !items[j].hasDT {
			return false
		}
		if !items[i].hasDT {
			return true
		}
		if !items[j].hasDT {
			return false
		}
		return items[i].parsedDT.Before(items[j].parsedDT)
	})
}

func (c *RedditCollector) fetchFeed(ctx context.Context, feedURL string) (string, error) {
	accept := "application/json, */*;q=0.8"
	lower := strings.ToLower(feedURL)
	if strings.HasSuffix(lower, ".rss") || strings.HasSuffix(lower, ".xml") ||
		strings.Contains(lower, ".rss?") || strings.Contains(lower, ".xml?") {
		accept = "application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8"
	}
	headers := map[string]string{
		"User-Agent": c.userAgent,
		"Accept":     accept,
		"Connection": "close",
	}
	return FetchWithRetry(ctx, c.retry, "reddit_gl_feed", func(ctx context.Context) (string, error) {
		body, _, err := FetchBoundedGET(ctx, c.client, feedURL, headers, 4*1024*1024, "reddit_gl_feed")
		if err != nil {
			return "", err
		}
		text := string(body)
		if strings.TrimSpace(text) == "" {
			return "", fmt.Errorf("reddit feed returned empty body (%s)", feedURL)
		}
		return text, nil
	})
}

func (c *RedditCollector) Fetch(ctx context.Context, cp *store.RedditCheckpoint) ([]domain.RawPost, *store.RedditCheckpoint, error) {
	if len(c.feedURLs) == 0 {
		return nil, nil, nil
	}

	var allParsed []redditParsedPost
	seenInCycle := make(map[string]struct{})
	var errs []string

	for _, feedURL := range c.feedURLs {
		payload, err := c.fetchFeed(ctx, feedURL)
		if err != nil {
			slog.Warn("reddit feed fetch failed", "url", feedURL, "err", err)
			errs = append(errs, fmt.Sprintf("%s: %v", feedURL, err))
			continue
		}
		parsed, err := ParseRedditFeed(payload, feedURL, c.excerptMaxRunes, c.now())
		if err != nil {
			slog.Warn("reddit feed parse failed", "url", feedURL, "err", err)
			errs = append(errs, fmt.Sprintf("%s: %v", feedURL, err))
			continue
		}
		for _, item := range parsed {
			if _, dup := seenInCycle[item.entryKey]; !dup {
				seenInCycle[item.entryKey] = struct{}{}
				allParsed = append(allParsed, item)
			}
		}
	}

	if len(errs) == len(c.feedURLs) {
		return nil, nil, fmt.Errorf("all reddit feeds failed: %s", strings.Join(errs, "; "))
	}
	if len(allParsed) == 0 {
		return nil, nil, nil
	}

	sortRedditPosts(allParsed)

	var priorSeenList []string
	priorSeenSet := make(map[string]struct{})
	if cp != nil {
		for _, id := range cp.SeenEntryIDs {
			if id != "" {
				if _, dup := priorSeenSet[id]; !dup {
					priorSeenSet[id] = struct{}{}
					priorSeenList = append(priorSeenList, id)
				}
			}
		}
		if cp.LastSeenEntryID != "" {
			if _, dup := priorSeenSet[cp.LastSeenEntryID]; !dup {
				priorSeenSet[cp.LastSeenEntryID] = struct{}{}
				priorSeenList = append(priorSeenList, cp.LastSeenEntryID)
			}
		}
	}

	var newItems []redditParsedPost
	var allIDs []string
	if cp == nil {
		if c.coldStartLimit > 0 && len(allParsed) > c.coldStartLimit {
			newItems = allParsed[len(allParsed)-c.coldStartLimit:]
		} else {
			newItems = allParsed
		}
		for _, p := range allParsed {
			allIDs = append(allIDs, p.entryKey)
		}
	} else {
		for _, p := range allParsed {
			if _, seen := priorSeenSet[p.entryKey]; !seen {
				newItems = append(newItems, p)
			}
		}
		if len(newItems) == 0 {
			slog.Info("reddit feeds unchanged")
			return nil, nil, nil
		}
		allIDs = append(allIDs, priorSeenList...)
		for _, p := range newItems {
			allIDs = append(allIDs, p.entryKey)
		}
	}

	mergedSeen := dedupeOrderTail(allIDs, redditMaxSeenIDs)
	newest := newItems[len(newItems)-1]
	update := &store.RedditCheckpoint{
		SeenEntryIDs:        mergedSeen,
		LastSeenEntryID:     newest.entryKey,
		LastSeenCreatedAt:   newest.post.CreatedAt,
		LastSeenTextSnippet: domain.TruncateRunes(newest.post.Text, c.snippetMaxRunes),
	}

	posts := make([]domain.RawPost, len(newItems))
	for i, item := range newItems {
		posts[i] = item.post
	}
	slog.Info("reddit collected posts", "count", len(posts))
	return posts, update, nil
}

func dedupeOrderTail(ids []string, limit int) []string {
	seen := make(map[string]struct{}, len(ids))
	out := make([]string, 0, len(ids))
	for _, id := range ids {
		if id == "" {
			continue
		}
		if _, dup := seen[id]; dup {
			continue
		}
		seen[id] = struct{}{}
		out = append(out, id)
	}
	if len(out) > limit {
		out = out[len(out)-limit:]
	}
	return out
}
