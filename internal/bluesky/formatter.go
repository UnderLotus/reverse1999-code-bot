package bluesky

import (
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/rivo/uniseg"

	"github.com/UnderLotus/reverse1999-code-bot/internal/domain"
)

const (
	MaxGraphemes = 300
	PostHeader   = "> New Redeem Codes"
	CodePrefix   = "\u00b7"
)

var FixedHashtags = []string{
	"#Reverse1999",
	"#リバース1999",
	"#重返未來1999",
}

func CountGraphemes(text string) int {
	return uniseg.GraphemeClusterCount(text)
}

func IsLikelyRedeemCode(code string) bool {
	text := strings.TrimSpace(code)
	if text == "" || utf8.RuneCountInString(text) > 64 {
		return false
	}
	if strings.Count(text, " ") > 2 {
		return false
	}
	hasWordChar := false
	for _, r := range text {
		switch r {
		case '。', '！', '？', '!', '?', '；', ';', '\n', '\r', '\t':
			return false
		}
		if unicode.IsLetter(r) || unicode.IsNumber(r) {
			hasWordChar = true
		}
	}
	return hasWordChar
}

type FormatResult struct {
	Text          string
	Kept          []domain.PublishableCode
	KeptByServer  map[string][]domain.PublishableCode
	ServersInPost []string
}

// FormatCompositePost builds a single compact Bluesky post within 300 graphemes.
// Trailing codes are trimmed from the last server backwards when over budget.
func FormatCompositePost(entries []domain.PublishableCode) (FormatResult, bool) {
	if len(entries) == 0 {
		return FormatResult{}, false
	}

	grouped := make(map[string][]domain.PublishableCode)
	for _, e := range entries {
		srv := domain.NormalizeServer(e.Server)
		if srv != "TW" && srv != "JP" && srv != "GL" {
			continue
		}
		e.Server = srv
		grouped[srv] = append(grouped[srv], e)
	}

	var servers []string
	for _, srv := range domain.CanonicalServers {
		if len(grouped[srv]) > 0 {
			servers = append(servers, srv)
		}
	}
	if len(servers) == 0 {
		return FormatResult{}, false
	}

	keptByServer := make(map[string][]domain.PublishableCode, len(servers))
	for _, srv := range servers {
		keptByServer[srv] = append([]domain.PublishableCode(nil), grouped[srv]...)
	}

	rebuild := func() string {
		var lines []string
		lines = append(lines, PostHeader, "")
		var labels []string
		seenLabel := make(map[string]struct{})
		for _, srv := range servers {
			sec := keptByServer[srv]
			if len(sec) == 0 {
				continue
			}
			lines = append(lines, "["+srv+"]")
			for _, e := range sec {
				lines = append(lines, CodePrefix+e.Code)
				url := e.SourceURL
				if url == "" {
					url = e.PostURL
				}
				lbl := domain.ShortLabelFor(e.Platform, e.Account, url, e.Server)
				if lbl != "" {
					if _, dup := seenLabel[lbl]; !dup {
						seenLabel[lbl] = struct{}{}
						labels = append(labels, lbl)
					}
				}
			}
			lines = append(lines, "")
		}
		if len(labels) > 0 {
			lines = append(lines, "Sources: "+strings.Join(labels, ", "))
		}
		lines = append(lines, strings.Join(FixedHashtags, " "))
		return strings.Join(lines, "\n")
	}

	dropOne := func() bool {
		for i := len(servers) - 1; i >= 0; i-- {
			srv := servers[i]
			if n := len(keptByServer[srv]); n > 0 {
				keptByServer[srv] = keptByServer[srv][:n-1]
				return true
			}
		}
		return false
	}

	text := rebuild()
	for CountGraphemes(text) > MaxGraphemes {
		if !dropOne() {
			return FormatResult{}, false
		}
		text = rebuild()
	}

	var kept []domain.PublishableCode
	var activeServers []string
	for _, srv := range servers {
		if len(keptByServer[srv]) > 0 {
			activeServers = append(activeServers, srv)
			kept = append(kept, keptByServer[srv]...)
		} else {
			delete(keptByServer, srv)
		}
	}
	if len(kept) == 0 {
		return FormatResult{}, false
	}

	return FormatResult{
		Text:          text,
		Kept:          kept,
		KeptByServer:  keptByServer,
		ServersInPost: activeServers,
	}, true
}
