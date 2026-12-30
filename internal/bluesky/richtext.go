package bluesky

import (
	"regexp"
)

type ByteSlice struct {
	ByteStart int `json:"byteStart"`
	ByteEnd   int `json:"byteEnd"`
}

type FacetFeature struct {
	Type string `json:"$type"`
	Tag  string `json:"tag"`
}

type Facet struct {
	Index    ByteSlice      `json:"index"`
	Features []FacetFeature `json:"features"`
}

// Matches ASCII word chars + Hiragana + Katakana (incl. U+30FC 'ー') + CJK Unified Ideographs.
var reHashtag = regexp.MustCompile(`#[A-Za-z0-9_\x{3040}-\x{309F}\x{30A0}-\x{30FF}\x{4E00}-\x{9FFF}]+`)

func isASCIIWordByte(b byte) bool {
	return (b >= 'A' && b <= 'Z') || (b >= 'a' && b <= 'z') || (b >= '0' && b <= '9') || b == '_'
}

// BuildHashtagFacets constructs AT Protocol tag facets with UTF-8 byte offsets.
func BuildHashtagFacets(text string) []Facet {
	matches := reHashtag.FindAllStringIndex(text, -1)
	if len(matches) == 0 {
		return nil
	}
	var facets []Facet
	for _, loc := range matches {
		start, end := loc[0], loc[1]
		if start > 0 && isASCIIWordByte(text[start-1]) {
			continue
		}
		tag := text[start+1 : end]
		facets = append(facets, Facet{
			Index: ByteSlice{ByteStart: start, ByteEnd: end},
			Features: []FacetFeature{{
				Type: "app.bsky.richtext.facet#tag",
				Tag:  tag,
			}},
		})
	}
	return facets
}
