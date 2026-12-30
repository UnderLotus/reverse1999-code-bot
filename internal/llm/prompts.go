package llm

import (
	"encoding/json"
	"strings"
	"unicode/utf8"

	"github.com/UnderLotus/reverse1999-code-bot/internal/domain"
)

const promptOutputContract = `## Hard output contract
Return JSON only. Do not include analysis, markdown fences, or text before or
after the JSON object.

{
  "codes": [
    {
      "post_id": "<input id>",
      "has_code": true,
      "codes_found": ["<exact redeemable value>", "..."],
      "server": "GL|JP|TW|UNKNOWN",
      "reward_description": "<source-stated reward or empty string>",
      "expiry_hint": "<source-stated expiry or empty string>",
      "code_in_image": false,
      "confidence": 0.0,
      "source_url": "<input source URL or empty string>"
    }
  ]
}

Return at least one item for every input post_id. If an input contains no
redeemable value, return has_code=false and codes_found=[]. If values in one
input belong to different servers or have different expiry_hint or
reward_description, return separate items with the same post_id so each value
keeps its own metadata.
`

const redemptionCodeConcept = `## What to extract
A redemption code is the exact value a player can enter in the game's exchange,
redeem, gift-code, or serial-code interface to claim an in-game benefit.

Recognize it by meaning and source structure, not by a narrow character pattern.
A real value may be short or long, numeric, alphanumeric, an English phrase, or
a Japanese/Chinese phrase, and may contain punctuation or spaces. A dedicated
code table/list, an explicit redeem instruction, or a value paired with rewards
or validity information is strong evidence.

Extract the redeemable value itself. Keep adjacent reward text and validity
information in their own fields. Navigation, article prose, event names, dates,
reward quantities, headings, and UI text are context rather than values unless
the source clearly presents them as the value a player should enter.

Cover every value supported by the source. Do not invent, normalize, translate,
or complete a value that is not present in the input.
`

const FacebookTWPrompt = "You extract Reverse: 1999 / 重返未來:1999 redemption codes from official Taiwan\n" +
	"Facebook posts collected through FetchRSS. The source is TW.\n\n" +
	redemptionCodeConcept + "\n" +
	"Posts may be long announcements. Determine whether they actually give a value\n" +
	"the player can enter. Labels such as 兌換碼, 序號, 補給福利, or 領取期限 provide\n" +
	"context, but the redeemable value is the text the player enters, not the label.\n" +
	"Preserve unusual Chinese or phrase-like values when the post presents them as\n" +
	"the code. Capture all values in the post and keep rewards/deadlines separate.\n\n" +
	promptOutputContract

const WikiruJPPrompt = "You extract currently listed Reverse: 1999 / リバース:1999 JP redemption codes\n" +
	"from the Wikiru exchange-code page. The source is JP.\n\n" +
	redemptionCodeConcept + "\n" +
	"The page contains wiki navigation plus code tables. Read table meaning: コード is\n" +
	"the value, 有効期間 is validity, 交換内容 is reward, and 備考 is context. Extract\n" +
	"all values in the current/latest code table, including values with an unknown or\n" +
	"open-ended validity. Japanese kana/kanji phrases can be the literal value to\n" +
	"enter; do not treat them as prose merely because they are natural language. Do\n" +
	"not re-emit entries that belong only to historical or expired tables. Page\n" +
	"chunks may contain only part of the document; decide from the headings and rows\n" +
	"visible in that chunk.\n\n" +
	promptOutputContract

const RedditGLPrompt = "You extract currently redeemable Reverse: 1999 Global codes from community\n" +
	"Reddit posts (such as r/Reverse1999Codes or r/Reverse1999). The source is GL.\n\n" +
	redemptionCodeConcept + "\n" +
	"Posts may include a `[Tags: ...]` flair line, a `Title:` line, and body text.\n" +
	"Community posts share new single codes, livestream drops, or active-code\n" +
	"summaries, and may also include questions, discussions, or posts tagged as\n" +
	"expired. Extract only values presented as currently active/redeemable GL codes.\n" +
	"Skip posts tagged as Expired or codes placed under an explicit Expired /\n" +
	"Inactive section. Do not treat Reddit usernames, subreddit names, patch version\n" +
	"numbers, or URLs as codes. Capture any stated rewards or expiry hints.\n\n" +
	promptOutputContract

const BahamutPrompt = "You extract Reverse: 1999 redemption codes from the maintained Bahamut\n" +
	"multi-server collection. One request may contain TW, JP, and GL source sections.\n" +
	"Assign the appropriate server to every extracted value.\n\n" +
	redemptionCodeConcept + "\n" +
	"## Bahamut table layout (one row = one code = one item)\n" +
	"Each section is a 3-column table formatted as `| col1 | col2 | col3 |`. Emit\n" +
	"one output item per code row (with `codes_found` containing that single row's\n" +
	"code):\n" +
	"- Column 1 (blank header): the literal redemption code to extract (ASCII token\n" +
	"  or Chinese/Japanese phrase).\n" +
	"- Column 2 (`更新日`): the date the maintainer added the row (or `-`). This is\n" +
	"  an update log date, NOT the expiry date — never put `更新日` into expiry_hint.\n" +
	"- Column 3 (`兌換期限`): put into expiry_hint only a redemption deadline\n" +
	"  explicitly stated for that row's code. If column 3 is empty, or only has\n" +
	"  remarks or an event schedule without stating a deadline for that code, leave\n" +
	"  expiry_hint as `\"\"`. Remarks in column 3 (such as `*...` notes) belong to\n" +
	"  that row as context — never extract them as codes.\n\n" +
	"If a fallback input uses flattened lines instead of pipes, follow the same\n" +
	"3-part row meaning (code, update date, optional expiry/remark) and still emit\n" +
	"one item per code row. Extract every code row in each section. The input server\n" +
	"field and section context are evidence, but the server in each output item is\n" +
	"your extraction decision.\n\n" +
	promptOutputContract

type promptPost struct {
	ID               string `json:"id"`
	Platform         string `json:"platform"`
	Account          string `json:"account"`
	Server           string `json:"server"`
	SourceURL        string `json:"source_url"`
	Text             string `json:"text"`
	SourceChunkIndex int    `json:"source_chunk_index,omitempty"`
	SourceChunkCount int    `json:"source_chunk_count,omitempty"`
}

func SelectSystemPrompt(p domain.RawPost) string {
	plat := strings.ToLower(p.Platform)
	switch {
	case plat == domain.PlatformFacebook || strings.HasPrefix(p.ID, "fb_"):
		return FacebookTWPrompt
	case plat == domain.PlatformWikiru || strings.HasPrefix(p.ID, "wikiru_"):
		return WikiruJPPrompt
	case plat == domain.PlatformReddit || strings.HasPrefix(p.ID, "rd_"):
		return RedditGLPrompt
	default:
		return BahamutPrompt
	}
}

func BuildUserPrompt(posts []domain.RawPost) string {
	entries := make([]promptPost, len(posts))
	for i, p := range posts {
		srv := p.Server
		if srv == "" {
			srv = "UNKNOWN"
		}
		entries[i] = promptPost{
			ID:               p.ID,
			Platform:         p.Platform,
			Account:          p.Account,
			Server:           srv,
			SourceURL:        p.URL,
			Text:             p.Text,
			SourceChunkIndex: p.SourceChunkIndex,
			SourceChunkCount: p.SourceChunkCount,
		}
	}
	b, _ := json.MarshalIndent(entries, "", "  ")
	return string(b)
}

func EstimateTokens(text string, ratio float64) int {
	if ratio <= 0 {
		ratio = 0.5
	}
	n := int(float64(utf8.RuneCountInString(text)) * ratio)
	if n < 1 {
		return 1
	}
	return n
}

func EstimatePromptTokens(posts []domain.RawPost, systemPrompt string, ratio float64) int {
	return EstimateTokens(systemPrompt, ratio) + EstimateTokens(BuildUserPrompt(posts), ratio)
}
