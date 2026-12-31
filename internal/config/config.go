package config

import (
	"fmt"
	"os"
	"strconv"
	"strings"
	"time"
)

const (
	DefaultDBPath               = "data/r1999_codes.db"
	DefaultJinaReaderBaseURL    = "https://r.jina.ai"
	DefaultJinaMaxBodyBytes     = 1048576
	DefaultBahamutThreadURL     = "https://forum.gamer.com.tw/C.php?bsn=75028&snA=2034"
	DefaultBahamutFetchProvider = "jina_reader"
	DefaultWikiruPageURL        = "https://reverse1999.wikiru.jp/?%E4%BA%A4%E6%8F%9B%E3%82%B3%E3%83%BC%E3%83%89"
	DefaultRedditFeedURL        = "https://arctic-shift.photon-reddit.com/api/posts/search?subreddit=Reverse1999Codes&limit=15&sort=desc"
	DefaultRedditUserAgent      = "r1999-code-bot/2.0 (public Reverse: 1999 code tracker)"
	DefaultFacebookAccountLabel = "Reverse1999_TW_Facebook"
	DefaultBlueskyServiceURL    = "https://bsky.social"
)

type Config struct {
	DBPath string

	JinaReaderBaseURL      string
	JinaReaderMaxBodyBytes int64

	WebRetryMaxAttempts int
	WebRetryBackoff     []time.Duration

	EnableBahamut            bool
	BahamutFetchProvider     string
	BahamutThreadURL         string
	BahamutJinaReaderBaseURL string
	BahamutJinaMaxBodyBytes  int64
	BahamutRequestTimeout    time.Duration

	EnableFacebook         bool
	FacebookFeedURL        string
	FacebookAccountLabel   string
	FacebookColdStartLimit int
	FacebookRequestTimeout time.Duration

	EnableWikiru         bool
	WikiruPageURL        string
	WikiruRequestTimeout time.Duration

	EnableReddit         bool
	RedditFeedURLs       []string
	RedditColdStartLimit int
	RedditUserAgent      string
	RedditRequestTimeout time.Duration

	LLMPrimaryBaseURL          string
	LLMPrimaryAPIKey           string
	LLMPrimaryModel            string
	LLMPrimaryReasoningEffort  string
	LLMFallbackBaseURL         string
	LLMFallbackAPIKey          string
	LLMFallbackModel           string
	LLMFallbackReasoningEffort string

	LLMMaxInputTokens       int
	LLMMaxOutputTokens      int
	LLMBatchMaxPosts        int
	LLMPromptTokenCharRatio float64
	LLMTimeout              time.Duration
	LLMRetryAttempts        int
	LLMRetryBackoff         time.Duration
	LLMRetryMinInterval     time.Duration
	LLMFailAlarmThreshold   int

	PublishDryRun          bool
	PublishMinInterval     time.Duration
	PublishMaxPerHour      int
	PublishMaxBatchesCycle int

	BlueskyHandle      string
	BlueskyAppPassword string
	BlueskyServiceURL  string
	BlueskyTimeout     time.Duration

	CycleInterval time.Duration

	RawJSONRetentionDays     int
	RawJSONRetentionMaxRows  int
	LLMAttemptRetentionDays  int
	CheckpointSnippetMaxRune int
	RawPayloadExcerptMaxRune int
}

func Load() (*Config, error) {
	jinaBase := envStr("JINA_READER_BASE_URL", DefaultJinaReaderBaseURL)
	jinaMaxBytes := envInt64("JINA_READER_MAX_BODY_BYTES", DefaultJinaMaxBodyBytes)

	cfg := &Config{
		DBPath: envStr("DB_PATH", DefaultDBPath),

		JinaReaderBaseURL:      jinaBase,
		JinaReaderMaxBodyBytes: jinaMaxBytes,

		WebRetryMaxAttempts: envInt("WEB_COLLECTOR_RETRY_MAX_ATTEMPTS", 4),
		WebRetryBackoff:     envDurationListSeconds("WEB_COLLECTOR_RETRY_BACKOFF_SECONDS", []time.Duration{3 * time.Second, 6 * time.Second, 9 * time.Second}),

		EnableBahamut:            envBool("ENABLE_BAHAMUT", true),
		BahamutFetchProvider:     strings.ToLower(strings.TrimSpace(envStr("BAHAMUT_FETCH_PROVIDER", DefaultBahamutFetchProvider))),
		BahamutThreadURL:         envStr("BAHAMUT_THREAD_URL", DefaultBahamutThreadURL),
		BahamutJinaReaderBaseURL: envStr("BAHAMUT_JINA_READER_BASE_URL", jinaBase),
		BahamutJinaMaxBodyBytes:  envInt64("BAHAMUT_JINA_MAX_BODY_BYTES", jinaMaxBytes),
		BahamutRequestTimeout:    envSeconds("BAHAMUT_REQUEST_TIMEOUT_SECONDS", 30),

		EnableFacebook:         envBool("ENABLE_FACEBOOK", true),
		FacebookFeedURL:        strings.TrimSpace(os.Getenv("FACEBOOK_FETCHRSS_FEED_URL")),
		FacebookAccountLabel:   envStr("FACEBOOK_ACCOUNT_LABEL", DefaultFacebookAccountLabel),
		FacebookColdStartLimit: envInt("FACEBOOK_COLD_START_LIMIT", 5),
		FacebookRequestTimeout: envSeconds("FACEBOOK_REQUEST_TIMEOUT_SECONDS", 30),

		EnableWikiru:         envBool("ENABLE_WIKIRU", true),
		WikiruPageURL:        envStr("WIKIRU_PAGE_URL", DefaultWikiruPageURL),
		WikiruRequestTimeout: envSeconds("WIKIRU_REQUEST_TIMEOUT_SECONDS", 30),

		EnableReddit:         envBool("ENABLE_REDDIT", true),
		RedditFeedURLs:       envStringList("REDDIT_FEED_URLS", []string{DefaultRedditFeedURL}),
		RedditColdStartLimit: envInt("REDDIT_COLD_START_LIMIT", 15),
		RedditUserAgent:      envStr("REDDIT_USER_AGENT", DefaultRedditUserAgent),
		RedditRequestTimeout: envSeconds("REDDIT_REQUEST_TIMEOUT_SECONDS", 30),

		LLMPrimaryBaseURL:          strings.TrimSpace(os.Getenv("LLM_PRIMARY_BASE_URL")),
		LLMPrimaryAPIKey:           strings.TrimSpace(os.Getenv("LLM_PRIMARY_API_KEY")),
		LLMPrimaryModel:            strings.TrimSpace(os.Getenv("LLM_PRIMARY_MODEL")),
		LLMPrimaryReasoningEffort:  strings.ToLower(strings.TrimSpace(os.Getenv("LLM_PRIMARY_REASONING_EFFORT"))),
		LLMFallbackBaseURL:         strings.TrimSpace(os.Getenv("LLM_FALLBACK_BASE_URL")),
		LLMFallbackAPIKey:          strings.TrimSpace(os.Getenv("LLM_FALLBACK_API_KEY")),
		LLMFallbackModel:           strings.TrimSpace(os.Getenv("LLM_FALLBACK_MODEL")),
		LLMFallbackReasoningEffort: strings.ToLower(strings.TrimSpace(os.Getenv("LLM_FALLBACK_REASONING_EFFORT"))),

		LLMMaxInputTokens:       envInt("LLM_MAX_INPUT_TOKENS", 20000),
		LLMMaxOutputTokens:      envInt("LLM_MAX_OUTPUT_TOKENS", 8192),
		LLMBatchMaxPosts:        envInt("LLM_BATCH_MAX_POSTS", 12),
		LLMPromptTokenCharRatio: envFloat("LLM_PROMPT_TOKEN_CHAR_RATIO", 0.5),
		LLMTimeout:              envSeconds("LLM_TIMEOUT_SECONDS", 300),
		LLMRetryAttempts:        envInt("LLM_RETRY_ATTEMPTS", 3),
		LLMRetryBackoff:         envSeconds("LLM_RETRY_BACKOFF_SECONDS", 5),
		LLMRetryMinInterval:     envSeconds("LLM_RETRY_MIN_INTERVAL_SECONDS", 60),
		LLMFailAlarmThreshold:   envInt("LLM_FAIL_ALARM_THRESHOLD", 3),

		PublishDryRun:          envBool("PUBLISH_DRY_RUN", true),
		PublishMinInterval:     envSeconds("PUBLISH_MIN_INTERVAL_SECONDS", 900),
		PublishMaxPerHour:      envInt("PUBLISH_MAX_PER_HOUR", 4),
		PublishMaxBatchesCycle: max(1, envInt("PUBLISH_MAX_BATCHES_PER_CYCLE", 1)),

		BlueskyHandle:      strings.TrimSpace(os.Getenv("BLUESKY_HANDLE")),
		BlueskyAppPassword: strings.TrimSpace(os.Getenv("BLUESKY_APP_PASSWORD")),
		BlueskyServiceURL:  envStr("BLUESKY_SERVICE_URL", DefaultBlueskyServiceURL),
		BlueskyTimeout:     envSeconds("BLUESKY_POST_TIMEOUT_SECONDS", 30),

		CycleInterval: time.Duration(max(1, envInt("CYCLE_INTERVAL_HOURS", 6))) * time.Hour,

		RawJSONRetentionDays:     envInt("RAW_JSON_RETENTION_DAYS", 14),
		RawJSONRetentionMaxRows:  envInt("RAW_JSON_RETENTION_MAX_ROWS", 500),
		LLMAttemptRetentionDays:  envInt("LLM_ATTEMPT_RETENTION_DAYS", 7),
		CheckpointSnippetMaxRune: envInt("CHECKPOINT_SNIPPET_MAX_CHARS", 160),
		RawPayloadExcerptMaxRune: envInt("RAW_PAYLOAD_EXCERPT_MAX_CHARS", 1024),
	}

	if cfg.BahamutFetchProvider != "jina_reader" && cfg.BahamutFetchProvider != "desktop_html" {
		return nil, fmt.Errorf("unsupported BAHAMUT_FETCH_PROVIDER %q (want jina_reader or desktop_html)", cfg.BahamutFetchProvider)
	}
	if err := validateReasoningEffort("LLM_PRIMARY_REASONING_EFFORT", cfg.LLMPrimaryReasoningEffort); err != nil {
		return nil, err
	}
	if err := validateReasoningEffort("LLM_FALLBACK_REASONING_EFFORT", cfg.LLMFallbackReasoningEffort); err != nil {
		return nil, err
	}
	return cfg, nil
}

func validateReasoningEffort(envName, value string) error {
	switch value {
	case "", "none", "minimal", "low", "medium", "high":
		return nil
	default:
		return fmt.Errorf("unsupported %s %q (want none, minimal, low, medium, or high)", envName, value)
	}
}

func (c *Config) HasPrimaryLLM() bool {
	return c.LLMPrimaryBaseURL != "" && c.LLMPrimaryModel != ""
}

func (c *Config) HasFallbackLLM() bool {
	return c.LLMFallbackBaseURL != "" && c.LLMFallbackAPIKey != "" && c.LLMFallbackModel != ""
}

func (c *Config) FallbackPartialMissing() []string {
	var missing []string
	count := 0
	for _, kv := range []struct {
		name, val string
	}{
		{"LLM_FALLBACK_BASE_URL", c.LLMFallbackBaseURL},
		{"LLM_FALLBACK_API_KEY", c.LLMFallbackAPIKey},
		{"LLM_FALLBACK_MODEL", c.LLMFallbackModel},
	} {
		if kv.val != "" {
			count++
		} else {
			missing = append(missing, kv.name)
		}
	}
	if count == 0 || count == 3 {
		return nil
	}
	return missing
}

func envStr(key, def string) string {
	if v := strings.TrimSpace(os.Getenv(key)); v != "" {
		return v
	}
	return def
}

func envBool(key string, def bool) bool {
	raw, ok := os.LookupEnv(key)
	if !ok {
		return def
	}
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "true", "1", "yes", "on":
		return true
	case "false", "0", "no", "off":
		return false
	default:
		return def
	}
}

func envInt(key string, def int) int {
	raw := strings.TrimSpace(os.Getenv(key))
	if raw == "" {
		return def
	}
	v, err := strconv.Atoi(raw)
	if err != nil {
		return def
	}
	return v
}

func envInt64(key string, def int64) int64 {
	raw := strings.TrimSpace(os.Getenv(key))
	if raw == "" {
		return def
	}
	v, err := strconv.ParseInt(raw, 10, 64)
	if err != nil {
		return def
	}
	return v
}

func envFloat(key string, def float64) float64 {
	raw := strings.TrimSpace(os.Getenv(key))
	if raw == "" {
		return def
	}
	v, err := strconv.ParseFloat(raw, 64)
	if err != nil {
		return def
	}
	return v
}

func envSeconds(key string, defSeconds float64) time.Duration {
	secs := envFloat(key, defSeconds)
	if secs < 0 {
		secs = defSeconds
	}
	return time.Duration(secs * float64(time.Second))
}

func envDurationListSeconds(key string, def []time.Duration) []time.Duration {
	raw := strings.TrimSpace(os.Getenv(key))
	if raw == "" {
		return def
	}
	var out []time.Duration
	for _, part := range strings.Split(raw, ",") {
		part = strings.TrimSpace(part)
		if part == "" {
			continue
		}
		v, err := strconv.ParseFloat(part, 64)
		if err != nil {
			return def
		}
		out = append(out, time.Duration(v*float64(time.Second)))
	}
	if len(out) == 0 {
		return def
	}
	return out
}

func envStringList(key string, def []string) []string {
	raw, ok := os.LookupEnv(key)
	if !ok {
		return def
	}
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return nil
	}
	var out []string
	for _, part := range strings.Split(raw, ",") {
		part = strings.TrimSpace(part)
		if part != "" {
			out = append(out, part)
		}
	}
	return out
}
