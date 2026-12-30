package store

import (
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
)

const TransportCheckpointSchemaVersion = 2

type CheckpointRow struct {
	Source              string
	Account             string
	Server              string
	CursorType          string
	CursorValue         string
	CursorJSON          string
	LastSeenPostID      string
	LastSeenCreatedAt   string
	LastSeenTextSnippet string
}

func (s *Store) GetCheckpointRow(source, account, server string) (*CheckpointRow, error) {
	var row CheckpointRow
	err := s.db.QueryRow(`
		SELECT source, account, server, cursor_type,
		       COALESCE(cursor_value, ''),
		       COALESCE(cursor_json, ''),
		       COALESCE(last_seen_post_id, ''),
		       COALESCE(CAST(last_seen_created_at AS TEXT), ''),
		       COALESCE(last_seen_text_snippet, '')
		FROM pipeline_checkpoints
		WHERE source = ? AND account = ? AND server = ?
	`, source, account, server).Scan(
		&row.Source, &row.Account, &row.Server, &row.CursorType,
		&row.CursorValue, &row.CursorJSON, &row.LastSeenPostID,
		&row.LastSeenCreatedAt, &row.LastSeenTextSnippet,
	)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &row, nil
}

func (s *Store) UpsertCheckpointRow(row CheckpointRow) error {
	nullStr := func(v string) any {
		if v == "" {
			return nil
		}
		return v
	}
	_, err := s.db.Exec(`
		INSERT OR REPLACE INTO pipeline_checkpoints
			(source, account, server, cursor_type, cursor_value, cursor_json,
			 last_seen_post_id, last_seen_created_at, last_seen_text_snippet, updated_at)
		VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
	`,
		row.Source, row.Account, row.Server, row.CursorType,
		nullStr(row.CursorValue), nullStr(row.CursorJSON),
		nullStr(row.LastSeenPostID), nullStr(row.LastSeenCreatedAt),
		nullStr(row.LastSeenTextSnippet),
	)
	return err
}

// ── Facebook (TW) ────────────────────────────────────────────────────────────

type FacebookCheckpoint struct {
	LastSeenGUID        string `json:"last_seen_guid"`
	LastSeenCreatedAt   string `json:"last_seen_created_at"`
	LastSeenTextSnippet string `json:"last_seen_text_snippet"`
	LastSeenURL         string `json:"last_seen_url,omitempty"`
}

func (s *Store) LoadFacebookCheckpoint(account string) (*FacebookCheckpoint, error) {
	row, err := s.GetCheckpointRow("facebook", account, "TW")
	if err != nil || row == nil {
		return nil, err
	}
	return &FacebookCheckpoint{
		LastSeenGUID:        row.CursorValue,
		LastSeenCreatedAt:   row.LastSeenCreatedAt,
		LastSeenTextSnippet: row.LastSeenTextSnippet,
	}, nil
}

func (s *Store) SaveFacebookCheckpoint(account string, cp FacebookCheckpoint) error {
	return s.UpsertCheckpointRow(CheckpointRow{
		Source:              "facebook",
		Account:             account,
		Server:              "TW",
		CursorType:          "guid",
		CursorValue:         cp.LastSeenGUID,
		LastSeenCreatedAt:   cp.LastSeenCreatedAt,
		LastSeenTextSnippet: cp.LastSeenTextSnippet,
	})
}

// ── Bahamut (TW/JP/GL transport-aware checkpoint v2) ─────────────────────────

type BahamutSlot struct {
	LastSeenTextSHA256  string            `json:"last_seen_text_sha256"`
	LastSeenCreatedAt   string            `json:"last_seen_created_at,omitempty"`
	LastSeenURL         string            `json:"last_seen_url,omitempty"`
	LastSeenTextSnippet string            `json:"last_seen_text_snippet,omitempty"`
	FetchedAt           string            `json:"fetched_at,omitempty"`
	ObservedAt          string            `json:"observed_at,omitempty"`
	HTTPStatus          int               `json:"http_status,omitempty"`
	Title               string            `json:"title,omitempty"`
	CanonicalURL        string            `json:"canonical_url,omitempty"`
	ServerUpdateDates   map[string]string `json:"server_update_dates,omitempty"`
	Transport           string            `json:"transport,omitempty"`
	RawSourceKind       string            `json:"raw_source_kind,omitempty"`
}

type BahamutCheckpoint struct {
	SchemaVersion          int                    `json:"schema_version,omitempty"`
	LastCompletedTransport string                 `json:"last_completed_transport,omitempty"`
	TransportSlots         map[string]BahamutSlot `json:"transport_slots,omitempty"`

	// Legacy / top-level mirror fields preserved for compatibility with Python v2.
	LastSeenTextSHA256  string            `json:"last_seen_text_sha256,omitempty"`
	LastSeenCreatedAt   string            `json:"last_seen_created_at,omitempty"`
	LastSeenURL         string            `json:"last_seen_url,omitempty"`
	LastSeenTextSnippet string            `json:"last_seen_text_snippet,omitempty"`
	FetchedAt           string            `json:"fetched_at,omitempty"`
	HTTPStatus          int               `json:"http_status,omitempty"`
	ServerUpdateDates   map[string]string `json:"server_update_dates,omitempty"`

	Corrupted       bool   `json:"-"`
	CorruptedReason string `json:"-"`
}

func (c *BahamutCheckpoint) IsV2() bool {
	return c != nil && c.SchemaVersion == TransportCheckpointSchemaVersion && len(c.TransportSlots) > 0
}

func (c *BahamutCheckpoint) SlotSHA(transport string) string {
	if c == nil || c.Corrupted {
		return ""
	}
	if c.IsV2() {
		if slot, ok := c.TransportSlots[transport]; ok {
			return slot.LastSeenTextSHA256
		}
		return ""
	}
	return c.LastSeenTextSHA256
}

func isValidTransport(name string) bool {
	return name == "jina" || name == "direct"
}

func (s *Store) LoadBahamutCheckpoint() (*BahamutCheckpoint, error) {
	row, err := s.GetCheckpointRow("bahamut", "TW", "TW")
	if err != nil || row == nil {
		return nil, err
	}
	if row.CursorJSON != "" {
		var raw map[string]json.RawMessage
		if err := json.Unmarshal([]byte(row.CursorJSON), &raw); err != nil {
			return &BahamutCheckpoint{Corrupted: true, CorruptedReason: "invalid_json"}, nil
		}
		if raw == nil {
			return &BahamutCheckpoint{Corrupted: true, CorruptedReason: "top_level_not_dict"}, nil
		}
		var cp BahamutCheckpoint
		if err := json.Unmarshal([]byte(row.CursorJSON), &cp); err != nil {
			return &BahamutCheckpoint{Corrupted: true, CorruptedReason: "invalid_json"}, nil
		}
		if _, hasVer := raw["schema_version"]; hasVer {
			if cp.SchemaVersion != TransportCheckpointSchemaVersion {
				return &BahamutCheckpoint{
					Corrupted:       true,
					CorruptedReason: fmt.Sprintf("unsupported_schema_version:%d", cp.SchemaVersion),
				}, nil
			}
			if len(cp.TransportSlots) == 0 || !isValidTransport(cp.LastCompletedTransport) {
				return &BahamutCheckpoint{Corrupted: true, CorruptedReason: "invalid_transport_slots"}, nil
			}
			if _, ok := cp.TransportSlots[cp.LastCompletedTransport]; !ok {
				return &BahamutCheckpoint{Corrupted: true, CorruptedReason: "invalid_transport_slots"}, nil
			}
			for k, slot := range cp.TransportSlots {
				if !isValidTransport(k) || slot.LastSeenTextSHA256 == "" {
					return &BahamutCheckpoint{Corrupted: true, CorruptedReason: "invalid_transport_slots"}, nil
				}
			}
			return &cp, nil
		}
		if cp.LastSeenTextSHA256 == "" {
			cp.LastSeenTextSHA256 = row.CursorValue
		}
		if cp.LastSeenTextSnippet == "" {
			cp.LastSeenTextSnippet = row.LastSeenTextSnippet
		}
		return &cp, nil
	}
	return &BahamutCheckpoint{
		LastSeenTextSHA256:  row.CursorValue,
		LastSeenCreatedAt:   row.LastSeenCreatedAt,
		LastSeenTextSnippet: row.LastSeenTextSnippet,
	}, nil
}

func BuildBahamutCheckpointUpdate(prior *BahamutCheckpoint, transport string, slot BahamutSlot) BahamutCheckpoint {
	slots := make(map[string]BahamutSlot)
	if prior != nil && prior.IsV2() {
		maps.Copy(slots, prior.TransportSlots)
	}
	slot.Transport = transport
	slots[transport] = slot
	return BahamutCheckpoint{
		SchemaVersion:          TransportCheckpointSchemaVersion,
		LastCompletedTransport: transport,
		TransportSlots:         slots,
		LastSeenTextSHA256:     slot.LastSeenTextSHA256,
		LastSeenCreatedAt:      slot.LastSeenCreatedAt,
		LastSeenURL:            slot.LastSeenURL,
		LastSeenTextSnippet:    slot.LastSeenTextSnippet,
		FetchedAt:              slot.FetchedAt,
		HTTPStatus:             slot.HTTPStatus,
		ServerUpdateDates:      slot.ServerUpdateDates,
	}
}

func (s *Store) SaveBahamutCheckpoint(update BahamutCheckpoint) error {
	current, err := s.LoadBahamutCheckpoint()
	if err != nil {
		return err
	}
	if current != nil && current.Corrupted {
		return fmt.Errorf("refusing to overwrite corrupted bahamut checkpoint (%s)", current.CorruptedReason)
	}
	if current != nil && current.IsV2() && update.IsV2() {
		merged := make(map[string]BahamutSlot)
		maps.Copy(merged, current.TransportSlots)
		maps.Copy(merged, update.TransportSlots)
		update.TransportSlots = merged
	}
	raw, err := json.Marshal(update)
	if err != nil {
		return err
	}
	slot := update.TransportSlots[update.LastCompletedTransport]
	cursorVal := slot.LastSeenTextSHA256
	if cursorVal == "" {
		cursorVal = update.LastSeenTextSHA256
	}
	return s.UpsertCheckpointRow(CheckpointRow{
		Source:              "bahamut",
		Account:             "TW",
		Server:              "TW",
		CursorType:          "content_hash",
		CursorValue:         cursorVal,
		CursorJSON:          string(raw),
		LastSeenCreatedAt:   slot.LastSeenCreatedAt,
		LastSeenTextSnippet: slot.LastSeenTextSnippet,
	})
}

// ── Wikiru (JP) ──────────────────────────────────────────────────────────────

type WikiruCheckpoint struct {
	LastSeenCodePayloadSHA256 string `json:"last_seen_code_payload_sha256,omitempty"`
	LastSeenTextSHA256        string `json:"last_seen_text_sha256,omitempty"`
	LastSeenURL               string `json:"last_seen_url,omitempty"`
	LastSeenTextSnippet       string `json:"last_seen_text_snippet,omitempty"`
}

func (s *Store) LoadWikiruCheckpoint() (*WikiruCheckpoint, error) {
	row, err := s.GetCheckpointRow("wikiru", "Wikiru_JP", "JP")
	if err != nil || row == nil {
		return nil, err
	}
	var cp WikiruCheckpoint
	if row.CursorJSON != "" {
		_ = json.Unmarshal([]byte(row.CursorJSON), &cp)
	}
	if cp.LastSeenTextSHA256 == "" {
		cp.LastSeenTextSHA256 = row.CursorValue
	}
	if cp.LastSeenTextSnippet == "" {
		cp.LastSeenTextSnippet = row.LastSeenTextSnippet
	}
	return &cp, nil
}

func (s *Store) SaveWikiruCheckpoint(cp WikiruCheckpoint) error {
	raw, err := json.Marshal(cp)
	if err != nil {
		return err
	}
	cursorVal := cp.LastSeenCodePayloadSHA256
	if cursorVal == "" {
		cursorVal = cp.LastSeenTextSHA256
	}
	return s.UpsertCheckpointRow(CheckpointRow{
		Source:              "wikiru",
		Account:             "Wikiru_JP",
		Server:              "JP",
		CursorType:          "content_hash",
		CursorValue:         cursorVal,
		CursorJSON:          string(raw),
		LastSeenTextSnippet: cp.LastSeenTextSnippet,
	})
}

// ── Reddit (GL) ──────────────────────────────────────────────────────────────

type RedditCheckpoint struct {
	SeenEntryIDs        []string `json:"seen_entry_ids"`
	LastSeenEntryID     string   `json:"last_seen_entry_id"`
	LastSeenCreatedAt   string   `json:"last_seen_created_at,omitempty"`
	LastSeenTextSnippet string   `json:"last_seen_text_snippet,omitempty"`
}

func (s *Store) LoadRedditCheckpoint() (*RedditCheckpoint, error) {
	row, err := s.GetCheckpointRow("reddit", "Reddit_GL", "GL")
	if err != nil || row == nil {
		return nil, err
	}
	var cp RedditCheckpoint
	if row.CursorJSON != "" {
		_ = json.Unmarshal([]byte(row.CursorJSON), &cp)
	}
	if cp.LastSeenEntryID == "" {
		cp.LastSeenEntryID = row.CursorValue
	}
	if cp.LastSeenCreatedAt == "" {
		cp.LastSeenCreatedAt = row.LastSeenCreatedAt
	}
	if cp.LastSeenTextSnippet == "" {
		cp.LastSeenTextSnippet = row.LastSeenTextSnippet
	}
	if cp.LastSeenEntryID != "" {
		found := false
		for _, id := range cp.SeenEntryIDs {
			if id == cp.LastSeenEntryID {
				found = true
				break
			}
		}
		if !found {
			cp.SeenEntryIDs = append(cp.SeenEntryIDs, cp.LastSeenEntryID)
		}
	}
	return &cp, nil
}

func (s *Store) SaveRedditCheckpoint(cp RedditCheckpoint) error {
	raw, err := json.Marshal(cp)
	if err != nil {
		return err
	}
	return s.UpsertCheckpointRow(CheckpointRow{
		Source:              "reddit",
		Account:             "Reddit_GL",
		Server:              "GL",
		CursorType:          "reddit_entry_ids",
		CursorValue:         cp.LastSeenEntryID,
		CursorJSON:          string(raw),
		LastSeenPostID:      cp.LastSeenEntryID,
		LastSeenCreatedAt:   cp.LastSeenCreatedAt,
		LastSeenTextSnippet: cp.LastSeenTextSnippet,
	})
}
