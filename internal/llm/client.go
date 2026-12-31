package llm

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math"
	"net/http"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/UnderLotus/reverse1999-code-bot/internal/config"
	"github.com/UnderLotus/reverse1999-code-bot/internal/domain"
)

type formatMode string

const (
	modeJSONSchema formatMode = "json_schema"
	modeJSONObject formatMode = "json_object"
	modePlain      formatMode = "plain"
)

type AttemptRecorder func(postID string, batchIndex int, promptExcerpt, responseJSON string, success bool, errMsg string)

type BatchFailure struct {
	BatchIndex    int
	PostIDs       []string
	PrimaryError  string
	FallbackError string
}

type ExtractResult struct {
	Items            []domain.ExtractedItem
	CompletedPostIDs []string
	Failures         []BatchFailure
	BatchesAttempted int
	BatchesSucceeded int
	InputPosts       int
}

type endpoint struct {
	label           string
	baseURL         string
	apiKey          string
	model           string
	reasoningEffort string
}

func (e endpoint) configured() bool {
	return e.baseURL != "" && e.model != ""
}

func (e endpoint) isOpenRouter() bool {
	return strings.Contains(strings.ToLower(e.baseURL), "openrouter.ai") || strings.Contains(e.model, ":free")
}

func (e endpoint) probeMaxTokens() int {
	if e.reasoningEffort == "none" || (e.reasoningEffort == "" && e.isOpenRouter()) {
		return 16
	}
	return 512
}

func (e endpoint) key() string {
	return e.baseURL + "|" + e.model
}

type apiError struct {
	StatusCode int
	Body       string
}

func (e *apiError) Error() string {
	return fmt.Sprintf("HTTP %d: %s", e.StatusCode, e.Body)
}

type contractError struct {
	msg string
}

func (e *contractError) Error() string {
	return e.msg
}

type Client struct {
	httpClient      *http.Client
	primary         endpoint
	fallback        endpoint
	limits          BatchLimits
	maxOutputTokens int
	retryAttempts   int
	retryBackoff    time.Duration
	retryMinWait    time.Duration
	recorder        AttemptRecorder

	mu    sync.Mutex
	modes map[string]formatMode
}

func NewClient(cfg *config.Config, recorder AttemptRecorder) *Client {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.DisableKeepAlives = true
	c := &Client{
		httpClient: &http.Client{
			Timeout:   cfg.LLMTimeout,
			Transport: transport,
		},
		primary: endpoint{
			label:           "primary",
			baseURL:         strings.TrimRight(cfg.LLMPrimaryBaseURL, "/"),
			apiKey:          cfg.LLMPrimaryAPIKey,
			model:           cfg.LLMPrimaryModel,
			reasoningEffort: cfg.LLMPrimaryReasoningEffort,
		},
		limits: BatchLimits{
			MaxInputTokens: cfg.LLMMaxInputTokens,
			BatchMaxPosts:  cfg.LLMBatchMaxPosts,
			TokenCharRatio: cfg.LLMPromptTokenCharRatio,
		},
		maxOutputTokens: cfg.LLMMaxOutputTokens,
		retryAttempts:   cfg.LLMRetryAttempts,
		retryBackoff:    cfg.LLMRetryBackoff,
		retryMinWait:    cfg.LLMRetryMinInterval,
		recorder:        recorder,
		modes:           make(map[string]formatMode),
	}
	if cfg.HasFallbackLLM() {
		c.fallback = endpoint{
			label:           "fallback",
			baseURL:         strings.TrimRight(cfg.LLMFallbackBaseURL, "/"),
			apiKey:          cfg.LLMFallbackAPIKey,
			model:           cfg.LLMFallbackModel,
			reasoningEffort: cfg.LLMFallbackReasoningEffort,
		}
	}
	return c
}

var responseSchemaObj = map[string]any{
	"name":   "redeem_code_extraction",
	"strict": true,
	"schema": map[string]any{
		"type":                 "object",
		"additionalProperties": false,
		"properties": map[string]any{
			"codes": map[string]any{
				"type": "array",
				"items": map[string]any{
					"type":                 "object",
					"additionalProperties": false,
					"properties": map[string]any{
						"post_id":            map[string]any{"type": "string"},
						"has_code":           map[string]any{"type": "boolean"},
						"codes_found":        map[string]any{"type": "array", "items": map[string]any{"type": "string"}},
						"server":             map[string]any{"type": "string", "enum": []string{"GL", "JP", "TW", "UNKNOWN"}},
						"reward_description": map[string]any{"type": "string"},
						"expiry_hint":        map[string]any{"type": "string"},
						"code_in_image":      map[string]any{"type": "boolean"},
						"confidence":         map[string]any{"type": "number", "minimum": 0, "maximum": 1},
						"source_url":         map[string]any{"type": "string"},
					},
					"required": []string{
						"post_id", "has_code", "codes_found", "server",
						"reward_description", "expiry_hint", "code_in_image",
						"confidence", "source_url",
					},
				},
			},
		},
		"required": []string{"codes"},
	},
}

var probeSchemaObj = map[string]any{
	"name":   "response_format_capability_probe",
	"strict": true,
	"schema": map[string]any{
		"type":                 "object",
		"additionalProperties": false,
		"properties":           map[string]any{"ok": map[string]any{"type": "boolean"}},
		"required":             []string{"ok"},
	},
}

func (c *Client) ProbeCapabilities(ctx context.Context) map[string]string {
	results := make(map[string]string)
	for _, ep := range []endpoint{c.primary, c.fallback} {
		if !ep.configured() {
			if ep.label != "" {
				results[ep.label] = "unconfigured"
				slog.Info("llm capability probe", "endpoint", ep.label, "mode", "unconfigured")
			}
			continue
		}

		probeCtx, cancel := context.WithTimeout(ctx, min(c.httpClient.Timeout, 30*time.Second))
		mode, err := c.probeOne(probeCtx, ep)
		cancel()
		if err != nil {
			results[ep.label] = "unknown"
			slog.Warn("llm capability probe unresolved", "endpoint", ep.label, "model", ep.model, "err", err)
			continue
		}
		c.setMode(ep, mode)
		results[ep.label] = string(mode)
		slog.Info("llm capability probe", "endpoint", ep.label, "model", ep.model, "mode", mode)
	}
	return results
}

func (c *Client) probeOne(ctx context.Context, ep endpoint) (formatMode, error) {
	maxTokens := ep.probeMaxTokens()
	_, err := c.postChat(ctx, ep, "Return JSON only.", `Return {"ok":true}.`, modeJSONSchema, probeSchemaObj, 0, maxTokens)
	if err == nil {
		return modeJSONSchema, nil
	}
	var ae *apiError
	if !errors.As(err, &ae) {
		return "", err
	}
	if isNoCapableEndpoint(ae) {
		return modePlain, nil
	}
	if isUnsupportedSchema(ae) {
		_, err2 := c.postChat(ctx, ep, "Return JSON only.", `Return {"ok":true}.`, modeJSONObject, nil, 0, maxTokens)
		if err2 == nil {
			return modeJSONObject, nil
		}
		var ae2 *apiError
		if errors.As(err2, &ae2) {
			return modePlain, nil
		}
		return "", err2
	}
	return "", err
}

func (c *Client) getMode(ep endpoint) formatMode {
	c.mu.Lock()
	defer c.mu.Unlock()
	if m, ok := c.modes[ep.key()]; ok {
		return m
	}
	c.modes[ep.key()] = modeJSONSchema
	return modeJSONSchema
}

func (c *Client) setMode(ep endpoint, m formatMode) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.modes[ep.key()] = m
}

func (c *Client) ExtractCodes(ctx context.Context, posts []domain.RawPost) ExtractResult {
	res := ExtractResult{InputPosts: len(posts)}
	if len(posts) == 0 {
		return res
	}
	if !c.primary.configured() {
		ids := make([]string, len(posts))
		for i, p := range posts {
			ids[i] = p.ID
		}
		res.Failures = []BatchFailure{{
			BatchIndex:   0,
			PostIDs:      ids,
			PrimaryError: "primary LLM client not configured",
		}}
		return res
	}

	type groupKey struct {
		prompt   string
		platform string
		account  string
	}
	var groupOrder []groupKey
	grouped := make(map[groupKey][]domain.RawPost)
	for _, p := range posts {
		k := groupKey{
			prompt:   SelectSystemPrompt(p),
			platform: strings.ToLower(p.Platform),
			account:  strings.ToLower(p.Account),
		}
		if _, ok := grouped[k]; !ok {
			groupOrder = append(groupOrder, k)
		}
		grouped[k] = append(grouped[k], p)
	}

	type batchJob struct {
		posts        []domain.RawPost
		systemPrompt string
	}
	var jobs []batchJob
	for _, k := range groupOrder {
		batches, err := MakeBatches(grouped[k], k.prompt, c.limits)
		if err != nil {
			ids := make([]string, len(grouped[k]))
			for i, p := range grouped[k] {
				ids[i] = p.ID
			}
			res.Failures = append(res.Failures, BatchFailure{
				BatchIndex:   len(jobs) + 1,
				PostIDs:      ids,
				PrimaryError: err.Error(),
			})
			continue
		}
		for _, b := range batches {
			jobs = append(jobs, batchJob{posts: b, systemPrompt: k.prompt})
		}
	}

	expectedChunks := make(map[string]int)
	succeededChunks := make(map[string]int)
	for _, job := range jobs {
		for _, p := range job.posts {
			expectedChunks[p.ID]++
		}
	}

	for idx, job := range jobs {
		batchIndex := idx + 1
		postIDs := make([]string, len(job.posts))
		for i, p := range job.posts {
			postIDs[i] = p.ID
		}
		userPrompt := BuildUserPrompt(job.posts)
		res.BatchesAttempted++

		items, primaryErr := c.callWithRetry(ctx, c.primary, job.systemPrompt, userPrompt, batchIndex, postIDs)
		if primaryErr != nil {
			slog.Warn("primary llm batch failed", "batch", batchIndex, "err", primaryErr)
			if c.fallback.configured() {
				slog.Info("trying fallback llm model", "batch", batchIndex, "model", c.fallback.model)
				var fbErr error
				items, fbErr = c.callWithRetry(ctx, c.fallback, job.systemPrompt, userPrompt, batchIndex, postIDs)
				if fbErr != nil {
					slog.Error("fallback llm batch failed", "batch", batchIndex, "err", fbErr)
					res.Failures = append(res.Failures, BatchFailure{
						BatchIndex:    batchIndex,
						PostIDs:       postIDs,
						PrimaryError:  primaryErr.Error(),
						FallbackError: fbErr.Error(),
					})
					continue
				}
			} else {
				res.Failures = append(res.Failures, BatchFailure{
					BatchIndex:    batchIndex,
					PostIDs:       postIDs,
					PrimaryError:  primaryErr.Error(),
					FallbackError: "no fallback client configured",
				})
				continue
			}
		}

		res.BatchesSucceeded++
		for _, id := range postIDs {
			succeededChunks[id]++
		}
		res.Items = append(res.Items, items...)
	}

	for pid, want := range expectedChunks {
		if succeededChunks[pid] == want {
			res.CompletedPostIDs = append(res.CompletedPostIDs, pid)
		}
	}
	sort.Strings(res.CompletedPostIDs)
	return res
}

func (c *Client) callWithRetry(
	ctx context.Context,
	ep endpoint,
	systemPrompt string,
	userPrompt string,
	batchIndex int,
	postIDs []string,
) ([]domain.ExtractedItem, error) {
	record := func(success bool, respJSON, errMsg string) {
		if c.recorder == nil {
			return
		}
		for _, pid := range postIDs {
			c.recorder(pid, batchIndex, userPrompt, respJSON, success, errMsg)
		}
	}

	var lastErr error
	for attempt := 0; attempt <= c.retryAttempts; attempt++ {
		raw, err := c.callAdaptive(ctx, ep, systemPrompt, userPrompt)
		if err == nil {
			items, vErr := DecodeAndValidateResponse(raw, postIDs)
			if vErr == nil {
				record(true, raw, "")
				return items, nil
			}
			err = vErr
		}
		lastErr = err

		if !isRetryableLLMError(err) || attempt >= c.retryAttempts || ctx.Err() != nil {
			record(false, "", err.Error())
			return nil, err
		}

		backoff := time.Duration(float64(c.retryBackoff) * math.Pow(2, float64(attempt)))
		if backoff < c.retryMinWait {
			backoff = c.retryMinWait
		}
		slog.Warn("llm transient failure; retrying",
			"endpoint", ep.label, "attempt", attempt+1, "max", c.retryAttempts+1, "wait", backoff, "err", err)
		timer := time.NewTimer(backoff)
		select {
		case <-ctx.Done():
			timer.Stop()
			record(false, "", ctx.Err().Error())
			return nil, ctx.Err()
		case <-timer.C:
		}
	}
	record(false, "", lastErr.Error())
	return nil, lastErr
}

func (c *Client) callAdaptive(ctx context.Context, ep endpoint, systemPrompt, userPrompt string) (string, error) {
	mode := c.getMode(ep)
	content, err := c.postChat(ctx, ep, systemPrompt, userPrompt, mode, responseSchemaObj, 0.1, c.maxOutputTokens)
	if err == nil {
		return content, nil
	}

	var ae *apiError
	if !errors.As(err, &ae) || (!isUnsupportedSchema(ae) && !isNoCapableEndpoint(ae)) {
		return "", err
	}

	nextMode := modeJSONObject
	if isNoCapableEndpoint(ae) || mode == modeJSONObject {
		nextMode = modePlain
	}
	slog.Warn("llm downgrading response_format", "model", ep.model, "from", mode, "to", nextMode)
	c.setMode(ep, nextMode)
	return c.postChat(ctx, ep, systemPrompt, userPrompt, nextMode, responseSchemaObj, 0.1, c.maxOutputTokens)
}

func (c *Client) postChat(
	ctx context.Context,
	ep endpoint,
	systemPrompt string,
	userPrompt string,
	mode formatMode,
	schemaObj map[string]any,
	temperature float64,
	maxTokens int,
) (string, error) {
	payload := map[string]any{
		"model": ep.model,
		"messages": []map[string]string{
			{"role": "system", "content": systemPrompt},
			{"role": "user", "content": userPrompt},
		},
		"temperature": temperature,
		"max_tokens":  maxTokens,
	}
	switch mode {
	case modeJSONSchema:
		payload["response_format"] = map[string]any{
			"type":        "json_schema",
			"json_schema": schemaObj,
		}
	case modeJSONObject:
		payload["response_format"] = map[string]any{"type": "json_object"}
	}
	if ep.isOpenRouter() {
		switch ep.reasoningEffort {
		case "", "none":
			payload["reasoning"] = map[string]any{"enabled": false, "exclude": true}
		default:
			payload["reasoning"] = map[string]any{"effort": ep.reasoningEffort, "exclude": true}
		}
		payload["provider"] = map[string]any{"require_parameters": true}
	} else if ep.reasoningEffort != "" {
		payload["reasoning_effort"] = ep.reasoningEffort
	}

	bodyBytes, err := json.Marshal(payload)
	if err != nil {
		return "", err
	}
	url := ep.baseURL + "/chat/completions"
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(bodyBytes))
	if err != nil {
		return "", err
	}
	req.Close = true
	req.Header.Set("Content-Type", "application/json")
	if ep.apiKey != "" {
		req.Header.Set("Authorization", "Bearer "+ep.apiKey)
	}

	resp, err := c.httpClient.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()

	respBytes, err := io.ReadAll(io.LimitReader(resp.Body, 8*1024*1024))
	if err != nil {
		return "", err
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return "", &apiError{
			StatusCode: resp.StatusCode,
			Body:       domain.TruncateRunes(strings.TrimSpace(string(respBytes)), 500),
		}
	}

	var decoded struct {
		Choices []struct {
			Message struct {
				Content string `json:"content"`
			} `json:"message"`
		} `json:"choices"`
	}
	if err := json.Unmarshal(respBytes, &decoded); err != nil {
		return "", &contractError{msg: fmt.Sprintf("invalid chat completions envelope: %v", err)}
	}
	if len(decoded.Choices) == 0 || strings.TrimSpace(decoded.Choices[0].Message.Content) == "" {
		return "", &contractError{msg: "LLM returned empty content"}
	}
	return decoded.Choices[0].Message.Content, nil
}

func isUnsupportedSchema(ae *apiError) bool {
	if ae.StatusCode != http.StatusBadRequest {
		return false
	}
	msg := strings.ToLower(ae.Body)
	return strings.Contains(msg, "json_schema") || strings.Contains(msg, "response_format") || strings.Contains(msg, "schema")
}

func isNoCapableEndpoint(ae *apiError) bool {
	if ae.StatusCode != http.StatusNotFound {
		return false
	}
	msg := strings.ToLower(ae.Body)
	return strings.Contains(msg, "requested parameters") || strings.Contains(msg, "no endpoints")
}

func isRetryableLLMError(err error) bool {
	if err == nil {
		return false
	}
	var ce *contractError
	if errors.As(err, &ce) {
		return false
	}
	if errors.Is(err, context.Canceled) {
		return false
	}
	var ae *apiError
	if errors.As(err, &ae) {
		return ae.StatusCode == http.StatusTooManyRequests || (ae.StatusCode >= 500 && ae.StatusCode < 600)
	}
	// Network / timeout / EOF errors are retryable.
	return true
}

var requiredItemFields = map[string]struct{}{
	"post_id": {}, "has_code": {}, "codes_found": {}, "server": {},
	"reward_description": {}, "expiry_hint": {}, "code_in_image": {},
	"confidence": {}, "source_url": {},
}

func DecodeAndValidateResponse(raw string, expectedPostIDs []string) ([]domain.ExtractedItem, error) {
	if len(expectedPostIDs) == 0 {
		return nil, &contractError{msg: "LLM batch must contain at least one input post"}
	}

	var root map[string]json.RawMessage
	if err := json.Unmarshal([]byte(raw), &root); err != nil {
		return nil, &contractError{msg: fmt.Sprintf("LLM response is not valid JSON: %v", err)}
	}
	if len(root) != 1 || root["codes"] == nil {
		return nil, &contractError{msg: "LLM response root must contain only the 'codes' field"}
	}

	var rawItems []json.RawMessage
	if err := json.Unmarshal(root["codes"], &rawItems); err != nil {
		return nil, &contractError{msg: "LLM response 'codes' field must be a list"}
	}
	if len(rawItems) == 0 {
		return nil, &contractError{msg: "LLM response must contain one row per input post"}
	}

	items := make([]domain.ExtractedItem, 0, len(rawItems))
	actual := make(map[string]struct{}, len(rawItems))
	for i, ri := range rawItems {
		var obj map[string]json.RawMessage
		if err := json.Unmarshal(ri, &obj); err != nil || len(obj) != len(requiredItemFields) {
			return nil, &contractError{msg: fmt.Sprintf("LLM code item %d does not match required fields", i)}
		}
		for k := range requiredItemFields {
			if _, ok := obj[k]; !ok {
				return nil, &contractError{msg: fmt.Sprintf("LLM code item %d missing field %q", i, k)}
			}
		}

		var item domain.ExtractedItem
		if err := json.Unmarshal(obj["post_id"], &item.PostID); err != nil {
			return nil, &contractError{msg: fmt.Sprintf("LLM code item %d post_id must be a string", i)}
		}
		if err := json.Unmarshal(obj["server"], &item.Server); err != nil {
			return nil, &contractError{msg: fmt.Sprintf("LLM code item %d server must be a string", i)}
		}
		if err := json.Unmarshal(obj["reward_description"], &item.RewardDescription); err != nil {
			return nil, &contractError{msg: fmt.Sprintf("LLM code item %d reward_description must be a string", i)}
		}
		if err := json.Unmarshal(obj["expiry_hint"], &item.ExpiryHint); err != nil {
			return nil, &contractError{msg: fmt.Sprintf("LLM code item %d expiry_hint must be a string", i)}
		}
		if err := json.Unmarshal(obj["source_url"], &item.SourceURL); err != nil {
			return nil, &contractError{msg: fmt.Sprintf("LLM code item %d source_url must be a string", i)}
		}
		if err := json.Unmarshal(obj["has_code"], &item.HasCode); err != nil {
			return nil, &contractError{msg: fmt.Sprintf("LLM code item %d has_code must be boolean", i)}
		}
		if err := json.Unmarshal(obj["code_in_image"], &item.CodeInImage); err != nil {
			return nil, &contractError{msg: fmt.Sprintf("LLM code item %d code_in_image must be boolean", i)}
		}
		if err := json.Unmarshal(obj["codes_found"], &item.CodesFound); err != nil || item.CodesFound == nil {
			return nil, &contractError{msg: fmt.Sprintf("LLM code item %d codes_found must be a string list", i)}
		}
		if err := json.Unmarshal(obj["confidence"], &item.Confidence); err != nil || item.Confidence < 0 || item.Confidence > 1 || math.IsNaN(item.Confidence) {
			return nil, &contractError{msg: fmt.Sprintf("LLM code item %d confidence is invalid", i)}
		}
		switch item.Server {
		case "GL", "JP", "TW", "UNKNOWN":
		default:
			return nil, &contractError{msg: fmt.Sprintf("LLM code item %d server %q is invalid", i, item.Server)}
		}
		if item.HasCode != (len(item.CodesFound) > 0) {
			return nil, &contractError{msg: fmt.Sprintf("LLM code item %d has_code contradicts codes_found", i)}
		}

		actual[item.PostID] = struct{}{}
		items = append(items, item)
	}

	expected := make(map[string]struct{}, len(expectedPostIDs))
	for _, id := range expectedPostIDs {
		expected[id] = struct{}{}
	}
	var missing, foreign []string
	for id := range expected {
		if _, ok := actual[id]; !ok {
			missing = append(missing, id)
		}
	}
	for id := range actual {
		if _, ok := expected[id]; !ok {
			foreign = append(foreign, id)
		}
	}
	if len(missing) > 0 || len(foreign) > 0 {
		sort.Strings(missing)
		sort.Strings(foreign)
		var parts []string
		if len(missing) > 0 {
			parts = append(parts, "missing="+strings.Join(missing, ","))
		}
		if len(foreign) > 0 {
			parts = append(parts, "foreign="+strings.Join(foreign, ","))
		}
		return nil, &contractError{msg: "LLM response post_id coverage mismatch: " + strings.Join(parts, " ")}
	}

	return items, nil
}
