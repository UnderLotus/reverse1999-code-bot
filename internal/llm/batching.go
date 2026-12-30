package llm

import (
	"fmt"

	"github.com/UnderLotus/reverse1999-code-bot/internal/domain"
)

type BatchLimits struct {
	MaxInputTokens int
	BatchMaxPosts  int
	TokenCharRatio float64
}

func (l BatchLimits) textBudgetRunes(systemPrompt string) int {
	sysTokens := EstimateTokens(systemPrompt, l.TokenCharRatio)
	avail := max(100, l.MaxInputTokens-sysTokens-300)
	if l.TokenCharRatio > 0 {
		return max(200, int(float64(avail)/l.TokenCharRatio))
	}
	return max(200, avail)
}

// SplitPostText splits an oversized post into lossless overlapping rune chunks.
func SplitPostText(post domain.RawPost, systemPrompt string, limits BatchLimits) ([]domain.RawPost, error) {
	if EstimatePromptTokens([]domain.RawPost{post}, systemPrompt, limits.TokenCharRatio) <= limits.MaxInputTokens {
		return []domain.RawPost{post}, nil
	}

	runes := []rune(post.Text)
	budget := limits.textBudgetRunes(systemPrompt)
	overlap := min(400, max(80, budget/50))
	payloadBudget := max(100, budget-80)

	type span struct{ start, end int }
	var spans []span
	start := 0
	for start < len(runes) {
		end := min(len(runes), start+payloadBudget)
		if end < len(runes) {
			half := start + payloadBudget/2
			for i := end - 1; i >= half; i-- {
				if runes[i] == '\n' {
					end = i + 1
					break
				}
			}
		}
		spans = append(spans, span{start: start, end: end})
		if end >= len(runes) {
			break
		}
		start = max(start+1, end-overlap)
	}

	count := len(spans)
	chunks := make([]domain.RawPost, 0, count)
	for i, sp := range spans {
		chunk := post
		chunk.Text = fmt.Sprintf("[Source content chunk %d/%d]\n%s", i+1, count, string(runes[sp.start:sp.end]))
		chunk.SourceChunkIndex = i + 1
		chunk.SourceChunkCount = count
		if EstimatePromptTokens([]domain.RawPost{chunk}, systemPrompt, limits.TokenCharRatio) > limits.MaxInputTokens {
			return nil, fmt.Errorf("configured token limit %d cannot fit a lossless chunk for post %s", limits.MaxInputTokens, post.ID)
		}
		chunks = append(chunks, chunk)
	}
	return chunks, nil
}

func MakeBatches(posts []domain.RawPost, systemPrompt string, limits BatchLimits) ([][]domain.RawPost, error) {
	var expanded []domain.RawPost
	for _, p := range posts {
		chunks, err := SplitPostText(p, systemPrompt, limits)
		if err != nil {
			return nil, err
		}
		expanded = append(expanded, chunks...)
	}

	var batches [][]domain.RawPost
	var current []domain.RawPost
	for _, p := range expanded {
		tentative := append(append([]domain.RawPost(nil), current...), p)
		if len(current) > 0 && (len(tentative) > limits.BatchMaxPosts ||
			EstimatePromptTokens(tentative, systemPrompt, limits.TokenCharRatio) > limits.MaxInputTokens) {
			batches = append(batches, current)
			current = []domain.RawPost{p}
		} else {
			current = tentative
		}
	}
	if len(current) > 0 {
		batches = append(batches, current)
	}
	return batches, nil
}
