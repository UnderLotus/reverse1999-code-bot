package domain

import (
	"regexp"
	"slices"
	"strings"
	"time"
)

const (
	PlatformFacebook = "facebook"
	PlatformBahamut  = "bahamut"
	PlatformWikiru   = "wikiru_jp"
	PlatformReddit   = "reddit_gl"
)

const (
	AuthorityOfficial          = "official"
	AuthorityPublicWiki        = "public_wiki"
	AuthorityCommunityFeed     = "community_feed"
	AuthorityAttributableGuide = "attributable_guide"
	AuthorityBahamut           = "bahamut"
)

const (
	TagFacebookUnavailable          = "facebook_source_unavailable"
	TagBahamutUnavailable           = "bahamut_source_unavailable"
	TagWikiruUnavailable            = "wikiru_source_unavailable"
	TagRedditUnavailable            = "reddit_source_unavailable"
	TagFacebookAndBahamutUnavail    = "facebook_and_bahamut_unavailable"
	TagWikiruAndBahamutUnavail      = "wikiru_and_bahamut_unavailable"
	TagRedditAndBahamutUnavail      = "reddit_and_bahamut_unavailable"
	TagServerHealthFail             = "server_health_fail"
)

var CanonicalServers = []string{"TW", "JP", "GL"}

type RawPost struct {
	ID                       string
	Server                   string
	Account                  string
	Platform                 string
	Text                     string
	CreatedAt                string
	IsRetweet                bool
	HasImage                 bool
	URL                      string
	RawPayloadSHA256         string
	RawPayloadExcerpt        string
	RawSourceKind            string
	BaselineSuppressedReason *string
	IngestedRunID            *int64

	SourceChunkIndex int
	SourceChunkCount int
}

type ExtractedItem struct {
	PostID            string   `json:"post_id"`
	HasCode           bool     `json:"has_code"`
	CodesFound        []string `json:"codes_found"`
	Server            string   `json:"server"`
	RewardDescription string   `json:"reward_description"`
	ExpiryHint        string   `json:"expiry_hint"`
	CodeInImage       bool     `json:"code_in_image"`
	Confidence        float64  `json:"confidence"`
	SourceURL         string   `json:"source_url"`
}

type Observation struct {
	Code              string
	CodeNormalized    string
	Server            string
	ExpiryHint        string
	RewardDescription string
	SourceURL         string
	SourceAuthority   string
	CodeInImage       bool
	Confidence        float64
	PostID            string
}

type PublishableCode struct {
	ID                int64
	PostID            string
	Code              string
	Server            string
	RewardDescription string
	ExpiryHint        string
	ExpiryParsed      string
	SourceURL         string
	PostURL           string
	Platform          string
	Account           string
	ExtractedAt       string
}

func NormalizeCode(code string) string {
	return strings.ToUpper(strings.TrimSpace(code))
}

var serverAliases = map[string]string{
	"GL":     "GL",
	"EN":     "GL",
	"GLOBAL": "GL",
	"JP":     "JP",
	"JAPAN":  "JP",
	"日本語":    "JP",
	"TW":     "TW",
	"台灣":     "TW",
	"繁體":     "TW",
	"TWN":    "TW",
	"ZH-TW":  "TW",
}

func NormalizeServer(server string) string {
	s := strings.ToUpper(strings.TrimSpace(server))
	if s == "" {
		return "UNKNOWN"
	}
	if canonical, ok := serverAliases[s]; ok {
		return canonical
	}
	return s
}

func ServerOrder(server string) int {
	switch NormalizeServer(server) {
	case "TW":
		return 0
	case "JP":
		return 1
	case "GL":
		return 2
	default:
		return 99
	}
}

func AuthorityForPlatform(platform string) string {
	switch strings.ToLower(strings.TrimSpace(platform)) {
	case PlatformFacebook:
		return AuthorityOfficial
	case PlatformWikiru:
		return AuthorityPublicWiki
	case PlatformReddit:
		return AuthorityCommunityFeed
	default:
		return AuthorityBahamut
	}
}

func RankForAuthority(authority string) int {
	switch strings.ToLower(strings.TrimSpace(authority)) {
	case AuthorityOfficial:
		return 1
	case AuthorityPublicWiki:
		return 2
	case AuthorityCommunityFeed, AuthorityAttributableGuide:
		return 3
	case AuthorityBahamut:
		return 4
	default:
		return 5
	}
}

func ColdStartReasonForPlatform(platform string) (string, bool) {
	switch strings.ToLower(strings.TrimSpace(platform)) {
	case PlatformFacebook:
		return "facebook_cold_start_baseline", true
	case PlatformBahamut:
		return "bahamut_cold_start_baseline", true
	case PlatformWikiru:
		return "wikiru_cold_start_baseline", true
	case PlatformReddit:
		return "reddit_cold_start_baseline", true
	default:
		return "", false
	}
}

var (
	urlLabelPatterns = []struct {
		re    *regexp.Regexp
		label string
	}{
		{regexp.MustCompile(`(?i)forum\.gamer\.com\.tw`), "Bahamut"},
		{regexp.MustCompile(`(?i)reverse1999\.wikiru\.jp`), "JP-Wikiru"},
		{regexp.MustCompile(`(?i)reddit\.com/r/reverse1999`), "GL-Reddit"},
		{regexp.MustCompile(`(?i)arctic-shift\.photon-reddit\.com`), "GL-Reddit"},
		{regexp.MustCompile(`(?i)facebook\.com/Reverse1999`), "TW-Facebook"},
	}
)

func ShortLabelFor(platform, account, url, server string) string {
	plat := strings.ToLower(strings.TrimSpace(platform))
	acct := strings.ToUpper(strings.TrimSpace(account))
	srv := strings.ToUpper(strings.TrimSpace(server))

	if plat != "" && acct != "" {
		switch {
		case plat == PlatformFacebook && (acct == "REVERSE1999_TW_FACEBOOK" || acct == "@REVERSE1999_TW"):
			return "TW-Facebook"
		case plat == PlatformBahamut && acct == "兌換碼集中串":
			return "Bahamut"
		case plat == PlatformWikiru && acct == "WIKIRU_JP":
			return "JP-Wikiru"
		case plat == PlatformReddit && acct == "REDDIT_GL":
			return "GL-Reddit"
		}
	}

	switch plat {
	case PlatformBahamut:
		return "Bahamut"
	case PlatformReddit:
		return "GL-Reddit"
	case PlatformWikiru:
		return "JP-Wikiru"
	case PlatformFacebook:
		if srv != "" && srv != "TW" {
			return ""
		}
		return "TW-Facebook"
	}

	if url != "" {
		for _, p := range urlLabelPatterns {
			if p.re.MatchString(url) {
				if p.label == "TW-Facebook" && srv != "" && srv != "TW" {
					return ""
				}
				return p.label
			}
		}
	}
	return ""
}

func ComputeSourceUnavailableTags(facebookOK, bahamutOK, wikiruOK, redditOK bool) []string {
	var tags []string
	if !facebookOK {
		tags = append(tags, TagFacebookUnavailable)
	}
	if !bahamutOK {
		tags = append(tags, TagBahamutUnavailable)
	}
	if !wikiruOK {
		tags = append(tags, TagWikiruUnavailable)
	}
	if !redditOK {
		tags = append(tags, TagRedditUnavailable)
	}
	if !facebookOK && !bahamutOK {
		tags = append(tags, TagFacebookAndBahamutUnavail)
	}
	if !wikiruOK && !bahamutOK {
		tags = append(tags, TagWikiruAndBahamutUnavail)
	}
	if !redditOK && !bahamutOK {
		tags = append(tags, TagRedditAndBahamutUnavail)
	}
	return tags
}

func HasServerHealthFail(tags []string) bool {
	return slices.Contains(tags, TagFacebookAndBahamutUnavail) ||
		slices.Contains(tags, TagWikiruAndBahamutUnavail) ||
		slices.Contains(tags, TagRedditAndBahamutUnavail)
}

var (
	parseableDateRe = regexp.MustCompile(`^(\d{4})[/\-](\d{1,2})[/\-](\d{1,2})`)
	uselessExpiry   = map[string]struct{}{
		"never": {}, "none": {}, "-": {}, "tbd": {}, "未定": {},
		"無期限": {}, "無限期": {}, "无限期": {}, "no expiry": {}, "永久": {}, "unknown": {},
	}
)

func isUsableExpiry(value string) bool {
	v := strings.TrimSpace(value)
	if v == "" {
		return false
	}
	if _, bad := uselessExpiry[strings.ToLower(v)]; bad {
		return false
	}
	m := parseableDateRe.FindStringSubmatch(v)
	if len(m) != 4 {
		return false
	}
	_, err := time.Parse("2006-1-2", m[1]+"-"+m[2]+"-"+m[3])
	return err == nil
}

func ScoreFieldQuality(obs Observation) int {
	score := 0
	if isUsableExpiry(obs.ExpiryHint) {
		score++
	}
	if strings.TrimSpace(obs.RewardDescription) != "" {
		score++
	}
	if strings.TrimSpace(obs.SourceURL) != "" {
		score++
	}
	return score
}

func ReconcileSameCycle(observations []Observation) []Observation {
	if len(observations) == 0 {
		return nil
	}
	type bucketKey struct {
		code   string
		server string
	}
	var order []bucketKey
	buckets := make(map[bucketKey][]Observation)
	for _, obs := range observations {
		code := NormalizeCode(obs.Code)
		server := NormalizeServer(obs.Server)
		if code == "" || server == "UNKNOWN" {
			continue
		}
		obs.CodeNormalized = code
		obs.Server = server
		k := bucketKey{code: code, server: server}
		if _, exists := buckets[k]; !exists {
			order = append(order, k)
		}
		buckets[k] = append(buckets[k], obs)
	}

	winners := make([]Observation, 0, len(order))
	for _, k := range order {
		rows := buckets[k]
		best := rows[0]
		bestRank := RankForAuthority(best.SourceAuthority)
		bestQuality := ScoreFieldQuality(best)
		for _, candidate := range rows[1:] {
			cRank := RankForAuthority(candidate.SourceAuthority)
			cQuality := ScoreFieldQuality(candidate)
			if cRank < bestRank || (cRank == bestRank && cQuality > bestQuality) {
				best = candidate
				bestRank = cRank
				bestQuality = cQuality
			}
		}
		winners = append(winners, best)
	}
	return winners
}

func TruncateRunes(s string, maxRunes int) string {
	if maxRunes <= 0 {
		return ""
	}
	r := []rune(s)
	if len(r) <= maxRunes {
		return s
	}
	return string(r[:maxRunes])
}
