package collector

import (
	"context"
	"fmt"
	"net/http"
	"regexp"
	"strings"

	"golang.org/x/net/html"
)

type ReaderError struct {
	Reason string
}

func (e *ReaderError) Error() string {
	return e.Reason
}

var (
	reMultiBlankLines = regexp.MustCompile(`\n{3,}`)
	challengeMarkers  = []string{
		"title: just a moment",
		"requiring captcha",
		"captcha challenge",
		"access denied",
		"cf-chl-",
	}
)

func FetchJinaMarkdown(
	ctx context.Context,
	client *http.Client,
	retry RetryPolicy,
	jinaBaseURL string,
	sourceURL string,
	maxBytes int64,
	label string,
) (string, error) {
	readerURL := strings.TrimRight(jinaBaseURL, "/") + "/" + sourceURL
	headers := map[string]string{
		"Accept":          "text/markdown",
		"X-No-Cache":      "true",
		"X-Respond-With":  "markdown",
		"Connection":      "close",
	}

	return FetchWithRetry(ctx, retry, label, func(ctx context.Context) (string, error) {
		body, _, err := FetchBoundedGET(ctx, client, readerURL, headers, maxBytes, label)
		if err != nil {
			return "", err
		}
		text := strings.TrimSpace(string(body))
		if text == "" {
			return "", &ReaderError{Reason: "jina_empty_response"}
		}
		lower := strings.ToLower(text)
		for _, marker := range challengeMarkers {
			if strings.Contains(lower, marker) {
				return "", &ReaderError{Reason: "jina_challenge_response"}
			}
		}
		if !strings.Contains(lower, "markdown content:") {
			return "", &ReaderError{Reason: fmt.Sprintf("jina_missing_markdown_envelope:%s", sourceURL)}
		}
		return text, nil
	})
}

func ExtractMarkdownBody(raw string) string {
	const marker = "markdown content:"
	lower := strings.ToLower(raw)
	if idx := strings.Index(lower, marker); idx != -1 {
		if nl := strings.IndexByte(raw[idx:], '\n'); nl != -1 {
			raw = raw[idx+nl+1:]
		} else {
			raw = ""
		}
	}
	body := strings.ReplaceAll(raw, "\r\n", "\n")
	body = strings.ReplaceAll(body, "\r", "\n")
	body = reMultiBlankLines.ReplaceAllString(body, "\n\n")
	return strings.TrimSpace(body)
}

func HTMLToReadableText(rawHTML string) string {
	doc, err := html.Parse(strings.NewReader(rawHTML))
	if err != nil {
		return strings.TrimSpace(rawHTML)
	}
	var lines []string
	var walk func(*html.Node)
	walk = func(n *html.Node) {
		if n.Type == html.ElementNode {
			switch strings.ToLower(n.Data) {
			case "script", "style", "noscript", "svg":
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
	walk(doc)
	return strings.Join(lines, "\n")
}
