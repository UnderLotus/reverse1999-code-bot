package store

import (
	"context"
	"database/sql"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"

	_ "modernc.org/sqlite"

	"github.com/UnderLotus/reverse1999-code-bot/internal/domain"
)

//go:embed schema.sql
var schemaDDL string

var reBahamutLast1 = regexp.MustCompile(`[?&]last=1(?:&|$)`)

type Store struct {
	db  *sql.DB
	now func() time.Time
}

func Open(dbPath string) (*Store, error) {
	if dbPath != ":memory:" && !strings.HasPrefix(dbPath, "file:") {
		if dir := filepath.Dir(dbPath); dir != "" && dir != "." {
			if err := os.MkdirAll(dir, 0o755); err != nil {
				return nil, fmt.Errorf("create db dir: %w", err)
			}
		}
	}

	db, err := sql.Open("sqlite", dbPath)
	if err != nil {
		return nil, fmt.Errorf("open sqlite: %w", err)
	}
	db.SetMaxOpenConns(1)

	s := &Store{
		db:  db,
		now: func() time.Time { return time.Now().UTC() },
	}
	if err := s.init(); err != nil {
		_ = db.Close()
		return nil, err
	}
	return s, nil
}

func (s *Store) Close() error {
	return s.db.Close()
}

func (s *Store) SetClock(fn func() time.Time) {
	if fn != nil {
		s.now = fn
	}
}

func (s *Store) Ping(ctx context.Context) error {
	var one int
	return s.db.QueryRowContext(ctx, "SELECT 1").Scan(&one)
}

func (s *Store) init() error {
	for _, pragma := range []string{
		"PRAGMA journal_mode=WAL;",
		"PRAGMA foreign_keys=ON;",
		"PRAGMA busy_timeout=5000;",
	} {
		if _, err := s.db.Exec(pragma); err != nil {
			return fmt.Errorf("exec %s: %w", pragma, err)
		}
	}

	if _, err := s.db.Exec(schemaDDL); err != nil {
		return fmt.Errorf("apply schema: %w", err)
	}

	migrations := []struct {
		table, column, ddl string
	}{
		{"extracted_codes", "publish_state", "ALTER TABLE extracted_codes ADD COLUMN publish_state TEXT NOT NULL DEFAULT 'new'"},
		{"extracted_codes", "publish_suppressed_reason", "ALTER TABLE extracted_codes ADD COLUMN publish_suppressed_reason TEXT NULL"},
		{"raw_posts", "baseline_suppressed_reason", "ALTER TABLE raw_posts ADD COLUMN baseline_suppressed_reason TEXT NULL"},
		{"raw_posts", "ingested_run_id", "ALTER TABLE raw_posts ADD COLUMN ingested_run_id INTEGER NULL"},
	}
	for _, m := range migrations {
		if err := s.ensureColumn(m.table, m.column, m.ddl); err != nil {
			return err
		}
	}

	return s.backfillLLMCompletionsOnce()
}

func (s *Store) ensureColumn(table, column, ddl string) error {
	rows, err := s.db.Query(fmt.Sprintf("PRAGMA table_info(%s)", table))
	if err != nil {
		return err
	}
	defer rows.Close()

	for rows.Next() {
		var cid int
		var name, ctype string
		var notnull int
		var dflt any
		var pk int
		if err := rows.Scan(&cid, &name, &ctype, &notnull, &dflt, &pk); err != nil {
			return err
		}
		if name == column {
			return nil
		}
	}
	if err := rows.Err(); err != nil {
		return err
	}
	_, err = s.db.Exec(ddl)
	if err != nil && !strings.Contains(strings.ToLower(err.Error()), "duplicate column") {
		return err
	}
	return nil
}

func (s *Store) backfillLLMCompletionsOnce() error {
	const marker = "llm_post_completions_backfill_v1"
	var val string
	err := s.db.QueryRow("SELECT value FROM app_settings WHERE key = ?", marker).Scan(&val)
	if err == nil {
		return nil
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return err
	}
	tx, err := s.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()

	if _, err := tx.Exec(`
		INSERT OR IGNORE INTO llm_post_completions(post_id)
		SELECT DISTINCT post_id FROM llm_extraction_attempts WHERE success = 1
	`); err != nil {
		return err
	}
	if _, err := tx.Exec(`
		INSERT INTO app_settings(key, value) VALUES (?, 'done')
		ON CONFLICT(key) DO NOTHING
	`, marker); err != nil {
		return err
	}
	return tx.Commit()
}

func isUniqueConstraintErr(err error) bool {
	if err == nil {
		return false
	}
	msg := strings.ToLower(err.Error())
	return strings.Contains(msg, "unique constraint failed") || strings.Contains(msg, "constraint failed: unique")
}

// ── app_settings ─────────────────────────────────────────────────────────────

func (s *Store) GetSetting(key, def string) (string, error) {
	var val string
	err := s.db.QueryRow("SELECT value FROM app_settings WHERE key = ?", key).Scan(&val)
	if errors.Is(err, sql.ErrNoRows) {
		return def, nil
	}
	return val, err
}

func (s *Store) SetSetting(key, value string) error {
	_, err := s.db.Exec(`
		INSERT INTO app_settings (key, value, updated_at)
		VALUES (?, ?, CURRENT_TIMESTAMP)
		ON CONFLICT(key) DO UPDATE SET
			value = excluded.value,
			updated_at = CURRENT_TIMESTAMP
	`, key, value)
	return err
}

// ── pipeline_runs ────────────────────────────────────────────────────────────

type RunMetrics struct {
	PostsCollected int
	PostsNew       int
	LLMBatches     int
	CodesInserted  int
	PublishedCount int
}

func (s *Store) StartPipelineRun() (int64, error) {
	res, err := s.db.Exec("INSERT INTO pipeline_runs (status) VALUES ('running')")
	if err != nil {
		return 0, err
	}
	return res.LastInsertId()
}

func (s *Store) FinishPipelineRun(runID int64, status string, m RunMetrics, errMsg, sourceUnavailable string) error {
	var errVal, srcVal any
	if errMsg != "" {
		errVal = errMsg
	}
	if sourceUnavailable != "" {
		srcVal = sourceUnavailable
	}
	_, err := s.db.Exec(`
		UPDATE pipeline_runs SET
			finished_at = CURRENT_TIMESTAMP,
			status = ?,
			posts_collected = ?,
			posts_new = ?,
			posts_coarse_passed = ?,
			llm_batches = ?,
			codes_inserted = ?,
			published_count = ?,
			error = ?,
			source_unavailable = ?
		WHERE id = ?
	`, status, m.PostsCollected, m.PostsNew, m.PostsNew, m.LLMBatches, m.CodesInserted, m.PublishedCount, errVal, srcVal, runID)
	return err
}

// ── raw_posts ────────────────────────────────────────────────────────────────

func buildBoundedRawJSON(p domain.RawPost) any {
	if p.RawPayloadSHA256 == "" && p.RawSourceKind == "" && p.RawPayloadExcerpt == "" {
		return nil
	}
	payload := map[string]any{
		"source_kind": p.RawSourceKind,
		"sha256":      p.RawPayloadSHA256,
		"excerpt":     p.RawPayloadExcerpt,
	}
	if p.RawPayloadExcerpt != "" {
		payload["excerpt_bytes"] = len(p.RawPayloadExcerpt)
	}
	b, err := json.Marshal(payload)
	if err != nil {
		return nil
	}
	return string(b)
}

// InsertRawPost inserts a raw_post idempotently. Returns (inserted, rejected, err).
func (s *Store) InsertRawPost(p domain.RawPost) (bool, bool, error) {
	if p.URL != "" && reBahamutLast1.MatchString(p.URL) {
		return false, true, nil
	}
	var baselineVal any
	if p.BaselineSuppressedReason != nil {
		baselineVal = *p.BaselineSuppressedReason
	}
	var runIDVal any
	if p.IngestedRunID != nil {
		runIDVal = *p.IngestedRunID
	}
	var urlVal any
	if p.URL != "" {
		urlVal = p.URL
	}

	res, err := s.db.Exec(`
		INSERT OR IGNORE INTO raw_posts
			(id, server, account, platform, text, created_at,
			 is_retweet, has_image, url, raw_json,
			 baseline_suppressed_reason, ingested_run_id)
		VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
	`,
		p.ID, p.Server, p.Account, p.Platform, p.Text, p.CreatedAt,
		boolToInt(p.IsRetweet), boolToInt(p.HasImage), urlVal, buildBoundedRawJSON(p),
		baselineVal, runIDVal,
	)
	if err != nil {
		return false, false, err
	}
	n, _ := res.RowsAffected()
	return n > 0, false, nil
}

func (s *Store) GetRawPostsByIDs(ids []string) ([]domain.RawPost, error) {
	if len(ids) == 0 {
		return nil, nil
	}
	placeholders := make([]string, len(ids))
	args := make([]any, len(ids))
	for i, id := range ids {
		placeholders[i] = "?"
		args[i] = id
	}
	query := fmt.Sprintf(`
		SELECT id, server, account, platform, text, CAST(created_at AS TEXT),
		       is_retweet, has_image, COALESCE(url, ''), baseline_suppressed_reason, ingested_run_id
		FROM raw_posts
		WHERE id IN (%s)
	`, strings.Join(placeholders, ","))
	return s.queryRawPosts(query, args...)
}

// GetUnprocessedPosts returns active-platform raw_posts without a durable
// llm_post_completions row whose latest attempt is older than retryWindow
// (or never attempted). Respects legacy coarse_filter_results.passed=0 rows
// from pre-Go production databases so old discarded posts are never re-queued.
func (s *Store) GetUnprocessedPosts(limit int, retryWindow time.Duration) ([]domain.RawPost, error) {
	secs := int(retryWindow.Seconds())
	if secs < 0 {
		secs = 0
	}
	query := `
		SELECT rp.id, rp.server, rp.account, rp.platform, rp.text, CAST(rp.created_at AS TEXT),
		       rp.is_retweet, rp.has_image, COALESCE(rp.url, ''), rp.baseline_suppressed_reason, rp.ingested_run_id
		FROM raw_posts rp
		WHERE rp.platform IN ('facebook', 'bahamut', 'wikiru_jp', 'reddit_gl')
		  AND NOT EXISTS (
		      SELECT 1 FROM coarse_filter_results cfr
		      WHERE cfr.post_id = rp.id AND cfr.passed = 0
		  )
		  AND NOT EXISTS (
		      SELECT 1 FROM llm_post_completions lc
		      WHERE lc.post_id = rp.id
		  )
		  AND (
		      NOT EXISTS (
		          SELECT 1 FROM llm_extraction_attempts le
		          WHERE le.post_id = rp.id
		      )
		      OR datetime((
		          SELECT attempted_at FROM llm_extraction_attempts
		          WHERE post_id = rp.id
		          ORDER BY id DESC
		          LIMIT 1
		      )) < datetime('now', ?)
		  )
		ORDER BY rp.fetched_at ASC
		LIMIT ?
	`
	return s.queryRawPosts(query, fmt.Sprintf("-%d seconds", secs), limit)
}

func (s *Store) queryRawPosts(query string, args ...any) ([]domain.RawPost, error) {
	rows, err := s.db.Query(query, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	var out []domain.RawPost
	for rows.Next() {
		var p domain.RawPost
		var isRT, hasImg int
		var baseline sql.NullString
		var runID sql.NullInt64
		if err := rows.Scan(
			&p.ID, &p.Server, &p.Account, &p.Platform, &p.Text, &p.CreatedAt,
			&isRT, &hasImg, &p.URL, &baseline, &runID,
		); err != nil {
			return nil, err
		}
		p.IsRetweet = isRT != 0
		p.HasImage = hasImg != 0
		if baseline.Valid {
			v := baseline.String
			p.BaselineSuppressedReason = &v
		}
		if runID.Valid {
			v := runID.Int64
			p.IngestedRunID = &v
		}
		out = append(out, p)
	}
	return out, rows.Err()
}

// ── LLM attempts & durable completions ───────────────────────────────────────

func (s *Store) RecordLLMAttempt(postID string, batchIndex int, promptExcerpt, responseJSON string, success bool, errMsg string) error {
	var respVal, errVal any
	if responseJSON != "" {
		respVal = domain.TruncateRunes(responseJSON, 1000)
	}
	if errMsg != "" {
		errVal = domain.TruncateRunes(errMsg, 500)
	}
	_, err := s.db.Exec(`
		INSERT INTO llm_extraction_attempts
			(post_id, batch_index, prompt_excerpt, response_json, success, error_message)
		VALUES (?, ?, ?, ?, ?, ?)
	`, postID, batchIndex, domain.TruncateRunes(promptExcerpt, 500), respVal, boolToInt(success), errVal)
	return err
}

func (s *Store) MarkLLMPostCompletions(postIDs []string) error {
	if len(postIDs) == 0 {
		return nil
	}
	tx, err := s.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()

	stmt, err := tx.Prepare("INSERT OR IGNORE INTO llm_post_completions(post_id) VALUES (?)")
	if err != nil {
		return err
	}
	defer stmt.Close()

	for _, id := range postIDs {
		if id == "" {
			continue
		}
		if _, err := stmt.Exec(id); err != nil {
			return err
		}
	}
	return tx.Commit()
}

// ── extracted_codes & provenance ─────────────────────────────────────────────

type InsertCodeParams struct {
	PostID                  string
	Code                    string
	Server                  string
	SourceAuthority         string
	RewardDescription       string
	ExpiryHint              string
	CodeInImage             bool
	Confidence              float64
	SourceURL               string
	PublishState            string
	PublishSuppressedReason string
}

type InsertCodeOutcome struct {
	Inserted           bool
	ProvenanceRecorded bool
	CodeID             int64
}

func (s *Store) InsertCodeWithProvenance(p InsertCodeParams) (InsertCodeOutcome, error) {
	tx, err := s.db.Begin()
	if err != nil {
		return InsertCodeOutcome{}, err
	}
	defer tx.Rollback()

	out, err := s.insertCodeWithProvenanceTx(tx, p)
	if err != nil {
		return InsertCodeOutcome{}, err
	}
	if err := tx.Commit(); err != nil {
		return InsertCodeOutcome{}, err
	}
	return out, nil
}

func (s *Store) insertCodeWithProvenanceTx(tx *sql.Tx, p InsertCodeParams) (InsertCodeOutcome, error) {
	state := p.PublishState
	if state == "" {
		state = "new"
	}
	var expiryParsed any
	if parsed := ParseExpiryHint(p.ExpiryHint, s.now()); parsed != "" {
		expiryParsed = parsed
	}
	var suppressedReason any
	if p.PublishSuppressedReason != "" {
		suppressedReason = p.PublishSuppressedReason
	}

	res, err := tx.Exec(`
		INSERT INTO extracted_codes
			(post_id, code, server, reward_description, expiry_hint,
			 expiry_parsed, code_in_image, confidence, source_url,
			 publish_state, publish_suppressed_reason)
		VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
	`,
		p.PostID, p.Code, p.Server, p.RewardDescription, p.ExpiryHint,
		expiryParsed, boolToInt(p.CodeInImage), p.Confidence, p.SourceURL,
		state, suppressedReason,
	)
	if err == nil {
		id, _ := res.LastInsertId()
		return InsertCodeOutcome{Inserted: true, CodeID: id}, nil
	}
	if !isUniqueConstraintErr(err) {
		return InsertCodeOutcome{}, err
	}

	codeID, found, err := getCodeIDByCanonicalTx(tx, p.Code, p.Server)
	if err != nil || !found {
		return InsertCodeOutcome{}, err
	}
	recorded, err := recordProvenanceTx(tx, codeID, p.SourceAuthority, p.PostID, p.SourceURL)
	if err != nil {
		return InsertCodeOutcome{}, err
	}
	return InsertCodeOutcome{
		Inserted:           false,
		ProvenanceRecorded: recorded,
		CodeID:             codeID,
	}, nil
}

func getCodeIDByCanonicalTx(tx *sql.Tx, code, server string) (int64, bool, error) {
	codeN := domain.NormalizeCode(code)
	srvN := domain.NormalizeServer(server)
	if codeN == "" || srvN == "UNKNOWN" {
		return 0, false, nil
	}
	var id int64
	err := tx.QueryRow(`
		SELECT id FROM extracted_codes
		WHERE code = ? COLLATE NOCASE AND server = ? COLLATE NOCASE
		ORDER BY id ASC LIMIT 1
	`, codeN, srvN).Scan(&id)
	if errors.Is(err, sql.ErrNoRows) {
		return 0, false, nil
	}
	if err != nil {
		return 0, false, err
	}
	return id, true, nil
}

func recordProvenanceTx(tx *sql.Tx, codeID int64, authority, postID, postURL string) (bool, error) {
	if codeID == 0 || authority == "" || postID == "" {
		return false, nil
	}
	var urlVal any
	if postURL != "" {
		urlVal = postURL
	}
	res, err := tx.Exec(`
		INSERT OR IGNORE INTO extracted_code_provenance
			(code_id, source_authority, post_id, post_url)
		VALUES (?, ?, ?, ?)
	`, codeID, authority, postID, urlVal)
	if err != nil {
		return false, err
	}
	n, _ := res.RowsAffected()
	return n > 0, nil
}

func (s *Store) RecordCodeProvenanceByCanonical(code, server, authority, postID, postURL string) (bool, error) {
	tx, err := s.db.Begin()
	if err != nil {
		return false, err
	}
	defer tx.Rollback()

	codeID, found, err := getCodeIDByCanonicalTx(tx, code, server)
	if err != nil || !found {
		return false, err
	}
	recorded, err := recordProvenanceTx(tx, codeID, authority, postID, postURL)
	if err != nil {
		return false, err
	}
	return recorded, tx.Commit()
}

// PromoteSameCycleBaselineSuppression promotes a baseline_suppressed code to
// 'new' when a non-baseline observation from the same ingestion cycle arrives.
func (s *Store) PromoteSameCycleBaselineSuppression(codeID int64, observingPostID string) (bool, error) {
	if codeID == 0 || observingPostID == "" {
		return false, nil
	}
	res, err := s.db.Exec(`
		UPDATE extracted_codes
		SET publish_state = 'new',
		    publish_suppressed_reason = NULL
		WHERE id = ?
		  AND published = 0
		  AND publish_state = 'baseline_suppressed'
		  AND EXISTS (
		      SELECT 1
		      FROM raw_posts rp_canon
		      JOIN raw_posts rp_obs ON rp_obs.id = ?
		      WHERE rp_canon.id = extracted_codes.post_id
		        AND rp_canon.ingested_run_id IS NOT NULL
		        AND rp_obs.ingested_run_id IS NOT NULL
		        AND rp_canon.ingested_run_id = rp_obs.ingested_run_id
		  )
	`, codeID, observingPostID)
	if err != nil {
		return false, err
	}
	n, _ := res.RowsAffected()
	return n > 0, nil
}

func (s *Store) MarkExpiredCodes() (int64, error) {
	nowStr := s.now().UTC().Format("2006-01-02 15:04:05")
	res, err := s.db.Exec(`
		UPDATE extracted_codes
		SET published = -1
		WHERE expiry_parsed IS NOT NULL
		  AND datetime(expiry_parsed) <= datetime(?)
		  AND published = 0
	`, nowStr)
	if err != nil {
		return 0, err
	}
	n, _ := res.RowsAffected()
	return n, nil
}

func (s *Store) GetUnpublishedCodes() ([]domain.PublishableCode, error) {
	nowStr := s.now().UTC().Format("2006-01-02 15:04:05")
	rows, err := s.db.Query(`
		SELECT ec.id, ec.post_id, ec.code, ec.server,
		       COALESCE(ec.reward_description, ''),
		       COALESCE(ec.expiry_hint, ''),
		       COALESCE(CAST(ec.expiry_parsed AS TEXT), ''),
		       COALESCE(ec.source_url, ''),
		       COALESCE(rp.url, ''),
		       COALESCE(rp.platform, ''),
		       COALESCE(rp.account, ''),
		       COALESCE(CAST(ec.extracted_at AS TEXT), '')
		FROM extracted_codes ec
		JOIN raw_posts rp ON rp.id = ec.post_id
		WHERE ec.published = 0
		  AND (ec.expiry_parsed IS NULL OR datetime(ec.expiry_parsed) > datetime(?))
		  AND (ec.publish_state IS NULL OR ec.publish_state = 'new')
		  AND UPPER(ec.server) IN ('TW', 'JP', 'GL', 'EN')
		ORDER BY
		  CASE UPPER(ec.server)
		    WHEN 'TW' THEN 1
		    WHEN 'JP' THEN 2
		    WHEN 'GL' THEN 3
		    WHEN 'EN' THEN 3
		    ELSE 4
		  END ASC,
		  ec.extracted_at ASC,
		  ec.id ASC
	`, nowStr)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	var out []domain.PublishableCode
	for rows.Next() {
		var c domain.PublishableCode
		if err := rows.Scan(
			&c.ID, &c.PostID, &c.Code, &c.Server,
			&c.RewardDescription, &c.ExpiryHint, &c.ExpiryParsed,
			&c.SourceURL, &c.PostURL, &c.Platform, &c.Account, &c.ExtractedAt,
		); err != nil {
			return nil, err
		}
		out = append(out, c)
	}
	return out, rows.Err()
}

type QueueBreakdown struct {
	Expired          int
	Suppressed       int
	AlreadyPublished int
	Total            int
}

func (s *Store) GetQueueBreakdown30d() (QueueBreakdown, error) {
	cutoff := s.now().UTC().AddDate(0, 0, -30).Format("2006-01-02 15:04:05")
	nowStr := s.now().UTC().Format("2006-01-02 15:04:05")
	rows, err := s.db.Query(`
		SELECT published, COALESCE(CAST(expiry_parsed AS TEXT), ''), COALESCE(publish_state, 'new')
		FROM extracted_codes
		WHERE datetime(extracted_at) >= datetime(?)
	`, cutoff)
	if err != nil {
		return QueueBreakdown{}, err
	}
	defer rows.Close()

	var b QueueBreakdown
	for rows.Next() {
		var published int
		var expiryParsed, state string
		if err := rows.Scan(&published, &expiryParsed, &state); err != nil {
			return b, err
		}
		b.Total++
		switch {
		case published == 1:
			b.AlreadyPublished++
		case published == -1 || (published == 0 && expiryParsed != "" && normalizeTSPrefix(expiryParsed) <= nowStr):
			b.Expired++
		case published == 0 && state != "" && state != "new":
			b.Suppressed++
		}
	}
	return b, rows.Err()
}

func normalizeTSPrefix(ts string) string {
	ts = strings.ReplaceAll(ts, "T", " ")
	if len(ts) > 19 {
		return ts[:19]
	}
	return ts
}

// ── publish_attempts & rate limit queries ────────────────────────────────────

type PublishAttempt struct {
	CodeID          int64
	DryRun          bool
	RequestText     string
	Status          string
	HTTPStatus      int
	ProviderPostID  string
	ResponseExcerpt string
}

func (s *Store) RecordPublishAttempt(a PublishAttempt) error {
	var httpStatus, postID, excerpt any
	if a.HTTPStatus != 0 {
		httpStatus = a.HTTPStatus
	}
	if a.ProviderPostID != "" {
		postID = a.ProviderPostID
	}
	if a.ResponseExcerpt != "" {
		excerpt = a.ResponseExcerpt
	}
	_, err := s.db.Exec(`
		INSERT INTO publish_attempts
			(code_id, dry_run, request_text, status, http_status, provider_post_id, response_excerpt)
		VALUES (?, ?, ?, ?, ?, ?, ?)
	`, a.CodeID, boolToInt(a.DryRun), a.RequestText, a.Status, httpStatus, postID, excerpt)
	return err
}

func (s *Store) MarkBatchPublished(codeIDs []int64, postText, providerPostID string) error {
	tx, err := s.db.Begin()
	if err != nil {
		return err
	}
	defer tx.Rollback()

	for _, id := range codeIDs {
		if _, err := tx.Exec(`
			INSERT INTO publish_attempts
				(code_id, dry_run, request_text, status, http_status, provider_post_id, response_excerpt)
			VALUES (?, 0, ?, 'success', 200, ?, NULL)
		`, id, postText, providerPostID); err != nil {
			return err
		}
		if _, err := tx.Exec(`
			UPDATE extracted_codes SET published = 1, published_at = CURRENT_TIMESTAMP WHERE id = ?
		`, id); err != nil {
			return err
		}
	}
	return tx.Commit()
}

func (s *Store) CountRecentLivePosts(window time.Duration) (int, error) {
	cutoff := s.now().UTC().Add(-window).Format("2006-01-02 15:04:05")
	var count int
	err := s.db.QueryRow(`
		SELECT COUNT(DISTINCT provider_post_id)
		FROM publish_attempts
		WHERE status = 'success'
		  AND provider_post_id IS NOT NULL
		  AND datetime(attempted_at) > datetime(?)
	`, cutoff).Scan(&count)
	return count, err
}

func (s *Store) LatestLiveSuccessTime() (time.Time, bool, error) {
	var raw sql.NullString
	err := s.db.QueryRow(`
		SELECT CAST(MAX(attempted_at) AS TEXT)
		FROM publish_attempts
		WHERE status = 'success'
		  AND provider_post_id IS NOT NULL
	`).Scan(&raw)
	if err != nil {
		return time.Time{}, false, err
	}
	if !raw.Valid || raw.String == "" {
		return time.Time{}, false, nil
	}
	t, ok := ParseDBTimestamp(raw.String)
	return t, ok, nil
}

// ── cleanup ──────────────────────────────────────────────────────────────────

type CleanupStats struct {
	RawJSONCleared     int64
	LLMAttemptsCleared int64
}

func (s *Store) CleanupRawData(rawRetentionDays, rawMaxRows, llmRetentionDays int) (CleanupStats, error) {
	now := s.now().UTC()
	rawCutoff := now.AddDate(0, 0, -rawRetentionDays).Format("2006-01-02 15:04:05")
	llmCutoff := now.AddDate(0, 0, -llmRetentionDays).Format("2006-01-02 15:04:05")

	tx, err := s.db.Begin()
	if err != nil {
		return CleanupStats{}, err
	}
	defer tx.Rollback()

	var stats CleanupStats
	res, err := tx.Exec(`
		UPDATE raw_posts
		SET raw_json = NULL
		WHERE raw_json IS NOT NULL
		  AND datetime(fetched_at) < datetime(?)
	`, rawCutoff)
	if err != nil {
		return stats, err
	}
	stats.RawJSONCleared, _ = res.RowsAffected()

	var totalWithPayload int
	if err := tx.QueryRow("SELECT COUNT(*) FROM raw_posts WHERE raw_json IS NOT NULL").Scan(&totalWithPayload); err != nil {
		return stats, err
	}
	if totalWithPayload > rawMaxRows {
		excess := totalWithPayload - rawMaxRows
		res, err := tx.Exec(`
			UPDATE raw_posts SET raw_json = NULL
			WHERE raw_json IS NOT NULL AND id IN (
				SELECT id FROM raw_posts
				WHERE raw_json IS NOT NULL
				ORDER BY fetched_at ASC, id ASC
				LIMIT ?
			)
		`, excess)
		if err != nil {
			return stats, err
		}
		n, _ := res.RowsAffected()
		stats.RawJSONCleared += n
	}

	res, err = tx.Exec(`
		UPDATE llm_extraction_attempts
		SET prompt_excerpt = NULL,
		    response_json = NULL,
		    error_message = NULL,
		    batch_index = -1
		WHERE datetime(attempted_at) < datetime(?)
		  AND (prompt_excerpt IS NOT NULL
		       OR response_json IS NOT NULL
		       OR error_message IS NOT NULL)
	`, llmCutoff)
	if err != nil {
		return stats, err
	}
	stats.LLMAttemptsCleared, _ = res.RowsAffected()

	return stats, tx.Commit()
}

func boolToInt(b bool) int {
	if b {
		return 1
	}
	return 0
}
