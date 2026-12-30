package collector

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"strconv"
	"strings"
	"time"
)

type HTTPStatusError struct {
	URL        string
	StatusCode int
	Label      string
}

func (e *HTTPStatusError) Error() string {
	return fmt.Sprintf("%s returned HTTP %d (%s)", e.Label, e.StatusCode, e.URL)
}

type OversizeError struct {
	Label string
	Limit int64
}

func (e *OversizeError) Error() string {
	return fmt.Sprintf("%s response exceeded %d bytes", e.Label, e.Limit)
}

type RedirectLoopError struct {
	URL    string
	Reason string
}

func (e *RedirectLoopError) Error() string {
	return fmt.Sprintf("%s (%s)", e.Reason, e.URL)
}

type RetryPolicy struct {
	MaxAttempts int
	Backoff     []time.Duration
}

func (p RetryPolicy) attempts() int {
	if p.MaxAttempts < 1 {
		return 1
	}
	return p.MaxAttempts
}

func (p RetryPolicy) delay(attempt int) time.Duration {
	if len(p.Backoff) == 0 {
		return 0
	}
	idx := attempt - 1
	if idx < 0 {
		idx = 0
	}
	if idx >= len(p.Backoff) {
		idx = len(p.Backoff) - 1
	}
	return p.Backoff[idx]
}

// FetchWithRetry retries transient transport errors only. HTTPStatusError,
// OversizeError, context cancellation, and parser/domain errors fail immediately.
func FetchWithRetry[T any](ctx context.Context, policy RetryPolicy, label string, fn func(context.Context) (T, error)) (T, error) {
	var zero T
	var lastErr error
	maxAttempts := policy.attempts()

	for attempt := 1; attempt <= maxAttempts; attempt++ {
		res, err := fn(ctx)
		if err == nil {
			return res, nil
		}
		if !isTransientNetErr(err) || ctx.Err() != nil {
			return zero, err
		}
		lastErr = err
		slog.Warn("collector transient error", "label", label, "attempt", attempt, "max_attempts", maxAttempts, "err", err)
		if attempt < maxAttempts {
			if d := policy.delay(attempt); d > 0 {
				timer := time.NewTimer(d)
				select {
				case <-ctx.Done():
					timer.Stop()
					return zero, ctx.Err()
				case <-timer.C:
				}
			}
		}
	}
	return zero, lastErr
}

func isTransientNetErr(err error) bool {
	if err == nil {
		return false
	}
	var httpErr *HTTPStatusError
	if errors.As(err, &httpErr) {
		return false
	}
	var oversizeErr *OversizeError
	if errors.As(err, &oversizeErr) {
		return false
	}
	var readerErr *ReaderError
	if errors.As(err, &readerErr) {
		return false
	}
	var redirectErr *RedirectLoopError
	if errors.As(err, &redirectErr) {
		return false
	}
	if strings.Contains(err.Error(), "stopped after ") && strings.Contains(err.Error(), " redirects") {
		return false
	}
	if errors.Is(err, context.Canceled) {
		return false
	}
	return true
}

// FetchBoundedGET performs a single non-pooled HTTP GET with a hard body cap.
func FetchBoundedGET(ctx context.Context, client *http.Client, url string, headers map[string]string, maxBytes int64, label string) ([]byte, int, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, 0, err
	}
	req.Close = true
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	if req.Header.Get("Connection") == "" {
		req.Header.Set("Connection", "close")
	}

	resp, err := client.Do(req)
	if err != nil {
		return nil, 0, err
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, resp.StatusCode, &HTTPStatusError{URL: url, StatusCode: resp.StatusCode, Label: label}
	}

	if maxBytes > 0 {
		if cl := strings.TrimSpace(resp.Header.Get("Content-Length")); cl != "" {
			if n, err := strconv.ParseInt(cl, 10, 64); err == nil && n > maxBytes {
				return nil, resp.StatusCode, &OversizeError{Label: label, Limit: maxBytes}
			}
		}
		data, err := io.ReadAll(io.LimitReader(resp.Body, maxBytes+1))
		if err != nil {
			return nil, resp.StatusCode, err
		}
		if int64(len(data)) > maxBytes {
			return nil, resp.StatusCode, &OversizeError{Label: label, Limit: maxBytes}
		}
		return data, resp.StatusCode, nil
	}

	data, err := io.ReadAll(resp.Body)
	return data, resp.StatusCode, err
}

func checkRedirect(req *http.Request, via []*http.Request) error {
	nextURL := req.URL.String()
	for _, prev := range via {
		if prev.URL.String() == nextURL {
			return &RedirectLoopError{URL: nextURL, Reason: "redirect loop"}
		}
	}
	if len(via) >= 10 {
		return &RedirectLoopError{URL: nextURL, Reason: "stopped after 10 redirects"}
	}
	return nil
}

func NewHTTPClient(timeout time.Duration) *http.Client {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.DisableKeepAlives = true
	return &http.Client{
		Timeout:       timeout,
		Transport:     transport,
		CheckRedirect: checkRedirect,
	}
}

func sha256Hex(s string) string {
	sum := sha256.Sum256([]byte(s))
	return hex.EncodeToString(sum[:])
}

var defaultUserAgents = []string{
	"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
	"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
	"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
}
