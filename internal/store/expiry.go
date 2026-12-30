package store

import (
	"regexp"
	"strconv"
	"strings"
	"time"
)

var (
	reYMDTime = regexp.MustCompile(
		`(\d{4})[/\-](\d{1,2})[/\-](\d{1,2})` +
			`(?:[T\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?` +
			`(?:([Zz])|([+-])([01]\d):([0-5]\d)|([+-])([01]\d)([0-5]\d))?)?`,
	)
	reMDTime = regexp.MustCompile(
		`(\d{1,2})/(\d{1,2})` +
			`(?:[\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?`,
	)
	reTZOffset = regexp.MustCompile(`(?i)(?:UTC|GMT)\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?`)
	reTZNamed  = regexp.MustCompile(`(?i)\b(JST|KST|CST|UTC|GMT)\b`)

	namedTZOffsets = map[string]int{
		"JST": 9,
		"KST": 9,
		"CST": 8,
		"UTC": 0,
		"GMT": 0,
	}

	reRangeSplit    = regexp.MustCompile(`(?i)(?:[~～]|至|\bto\b)`)
	reMDHyphenRange = regexp.MustCompile(
		`^\s*(\d{1,2}/\d{1,2}(?:\s+\d{1,2}:\d{2})?)\s*[-–—]\s*` +
			`(\d{1,2}/\d{1,2}(?:\s+\d{1,2}:\d{2})?)\s*$`,
	)
	reYMDRange = regexp.MustCompile(
		`(?i)(\d{4}[/\-]\d{1,2}[/\-]\d{1,2}` +
			`(?:[T\s]+\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?` +
			`(?:[Zz]|[+-][01]\d:[0-5]\d|[+-][01]\d[0-5]\d)?)?)` +
			`\s*(?:[~～–—]|-|至|\bto\b)\s*` +
			`(\d{4}[/\-]\d{1,2}[/\-]\d{1,2}` +
			`(?:[T\s]+\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?` +
			`(?:[Zz]|[+-][01]\d:[0-5]\d|[+-][01]\d[0-5]\d)?)?)`,
	)

	hintNoExpiry = map[string]struct{}{
		"never": {}, "無期限": {}, "無限期": {}, "no expiry": {}, "永久": {}, "无限期": {},
		"-": {}, "": {}, "unknown": {}, "none": {}, "tbd": {}, "未定": {},
	}
)

func extractTZOffsetMinutes(text string) int {
	if m := reTZOffset.FindStringSubmatch(text); len(m) == 4 {
		sign := 1
		if m[1] == "-" {
			sign = -1
		}
		hours, _ := strconv.Atoi(m[2])
		mins := 0
		if m[3] != "" {
			mins, _ = strconv.Atoi(m[3])
		}
		return sign * (hours*60 + mins)
	}
	if m := reTZNamed.FindStringSubmatch(text); len(m) == 2 {
		if h, ok := namedTZOffsets[strings.ToUpper(m[1])]; ok {
			return h * 60
		}
	}
	return 0
}

func resolveYearlessMD(month int, now time.Time) int {
	nowMonth := int(now.Month())
	if nowMonth >= 11 && month <= 2 {
		return now.Year() + 1
	}
	if nowMonth <= 2 && month >= 11 {
		return now.Year() - 1
	}
	return now.Year()
}

func isValidCalendarDate(year, month, day, hour, minute, second int) (time.Time, bool) {
	if month < 1 || month > 12 || day < 1 || day > 31 || hour < 0 || hour > 23 || minute < 0 || minute > 59 || second < 0 || second > 59 {
		return time.Time{}, false
	}
	t := time.Date(year, time.Month(month), day, hour, minute, second, 0, time.UTC)
	if t.Year() != year || int(t.Month()) != month || t.Day() != day {
		return time.Time{}, false
	}
	return t, true
}

func isASCIIByteDigit(b byte) bool {
	return b >= '0' && b <= '9'
}

func extractDatesFromFragment(fragment string, now time.Time, tzOffsetMin int) []time.Time {
	var out []time.Time
	type span struct{ start, end int }
	var consumed []span

	for _, loc := range reYMDTime.FindAllStringSubmatchIndex(fragment, -1) {
		sub := func(i int) string {
			if loc[2*i] < 0 {
				return ""
			}
			return fragment[loc[2*i]:loc[2*i+1]]
		}
		// Guard against matching a partial date like "-0500" followed by another digit/slash/hyphen
		// (matching Python's negative lookahead (?![\d\-/]) on compact +HHMM offset).
		compactOffset := sub(11) != ""
		if compactOffset {
			endIdx := loc[1]
			if endIdx < len(fragment) {
				next := fragment[endIdx]
				if isASCIIByteDigit(next) || next == '-' || next == '/' {
					compactOffset = false
				}
			}
		}

		year, _ := strconv.Atoi(sub(1))
		month, _ := strconv.Atoi(sub(2))
		day, _ := strconv.Atoi(sub(3))
		hour, minute, second := 23, 59, 59
		if sub(4) != "" {
			hour, _ = strconv.Atoi(sub(4))
			minute, _ = strconv.Atoi(sub(5))
			if sub(6) != "" {
				second, _ = strconv.Atoi(sub(6))
			} else {
				second = 0
			}
		}

		effectiveOffsetMin := tzOffsetMin
		switch {
		case sub(7) != "":
			effectiveOffsetMin = 0
		case sub(8) != "":
			sign := 1
			if sub(8) == "-" {
				sign = -1
			}
			oh, _ := strconv.Atoi(sub(9))
			om, _ := strconv.Atoi(sub(10))
			effectiveOffsetMin = sign * (oh*60 + om)
		case compactOffset:
			sign := 1
			if sub(11) == "-" {
				sign = -1
			}
			oh, _ := strconv.Atoi(sub(12))
			om, _ := strconv.Atoi(sub(13))
			effectiveOffsetMin = sign * (oh*60 + om)
		}

		dt, ok := isValidCalendarDate(year, month, day, hour, minute, second)
		if !ok {
			continue
		}
		dt = dt.Add(-time.Duration(effectiveOffsetMin) * time.Minute)
		out = append(out, dt)
		consumed = append(consumed, span{loc[0], loc[1]})
	}

	for _, loc := range reMDTime.FindAllStringSubmatchIndex(fragment, -1) {
		start, end := loc[0], loc[1]
		// Emulate (?<!\d)(\d{1,2})/(\d{1,2})(?!\d)
		if start > 0 && isASCIIByteDigit(fragment[start-1]) {
			continue
		}
		dayEnd := loc[5]
		if dayEnd < len(fragment) && isASCIIByteDigit(fragment[dayEnd]) {
			continue
		}
		overlapped := false
		for _, c := range consumed {
			if start >= c.start && start < c.end {
				overlapped = true
				break
			}
		}
		if overlapped {
			continue
		}

		sub := func(i int) string {
			if loc[2*i] < 0 {
				return ""
			}
			return fragment[loc[2*i]:loc[2*i+1]]
		}
		month, _ := strconv.Atoi(sub(1))
		day, _ := strconv.Atoi(sub(2))
		year := resolveYearlessMD(month, now)
		hour, minute, second := 23, 59, 59
		if sub(3) != "" {
			hour, _ = strconv.Atoi(sub(3))
			minute, _ = strconv.Atoi(sub(4))
			if sub(5) != "" {
				second, _ = strconv.Atoi(sub(5))
			} else {
				second = 0
			}
		}

		dt, ok := isValidCalendarDate(year, month, day, hour, minute, second)
		if !ok {
			continue
		}
		dt = dt.Add(-time.Duration(tzOffsetMin) * time.Minute)
		out = append(out, dt)
		_ = end
	}

	return out
}

func maxTime(dates []time.Time) time.Time {
	best := dates[0]
	for _, d := range dates[1:] {
		if d.After(best) {
			best = d
		}
	}
	return best
}

// ParseExpiryHint normalizes human-readable expiry text into SQLite UTC
// "YYYY-MM-DD HH:MM:SS" or empty string when permanent/unknown/unparseable.
func ParseExpiryHint(hint string, now time.Time) string {
	text := strings.TrimSpace(hint)
	if text == "" {
		return ""
	}
	if _, ok := hintNoExpiry[strings.ToLower(text)]; ok {
		return ""
	}
	if now.IsZero() {
		now = time.Now().UTC()
	} else {
		now = now.UTC()
	}

	tzOffsetMin := extractTZOffsetMinutes(text)

	if m := reYMDRange.FindStringSubmatch(text); len(m) == 3 {
		if dates := extractDatesFromFragment(m[2], now, tzOffsetMin); len(dates) > 0 {
			return maxTime(dates).UTC().Format("2006-01-02 15:04:05")
		}
	}

	if m := reMDHyphenRange.FindStringSubmatch(text); len(m) == 3 {
		if dates := extractDatesFromFragment(m[2], now, tzOffsetMin); len(dates) > 0 {
			return maxTime(dates).UTC().Format("2006-01-02 15:04:05")
		}
	}

	if reRangeSplit.MatchString(text) {
		rawParts := reRangeSplit.Split(text, -1)
		var parts []string
		for _, p := range rawParts {
			if p = strings.TrimSpace(p); p != "" {
				parts = append(parts, p)
			}
		}
		if len(parts) >= 2 {
			if dates := extractDatesFromFragment(parts[len(parts)-1], now, tzOffsetMin); len(dates) > 0 {
				return maxTime(dates).UTC().Format("2006-01-02 15:04:05")
			}
		}
	}

	dates := extractDatesFromFragment(text, now, tzOffsetMin)
	if len(dates) == 0 {
		return ""
	}
	return maxTime(dates).UTC().Format("2006-01-02 15:04:05")
}

// ParseDBTimestamp parses SQLite UTC CURRENT_TIMESTAMP or ISO-8601 strings to UTC time.
func ParseDBTimestamp(raw string) (time.Time, bool) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return time.Time{}, false
	}
	layouts := []string{
		time.RFC3339Nano,
		time.RFC3339,
		"2006-01-02T15:04:05.999999999-07:00",
		"2006-01-02T15:04:05-07:00",
		"2006-01-02 15:04:05.999999999-07:00",
		"2006-01-02 15:04:05-07:00",
		"2006-01-02 15:04:05",
		"2006-01-02T15:04:05",
		"2006-01-02T15:04:05.999999999",
		"2006-01-02 15:04:05.999999999",
	}
	for _, layout := range layouts {
		if t, err := time.Parse(layout, s); err == nil {
			return t.UTC(), true
		}
	}
	return time.Time{}, false
}
