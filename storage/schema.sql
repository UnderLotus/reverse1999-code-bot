-- R1999 Code Bot v2 — SQLite Schema
-- Follows §4.2 of the research report

CREATE TABLE IF NOT EXISTS raw_posts (
    id TEXT PRIMARY KEY,                  -- platform-specific ID (tweet ID / FB post ID)
    server TEXT NOT NULL,                 -- EN, JP, TW
    account TEXT NOT NULL,                -- @Reverse1999_GL, etc.
    platform TEXT NOT NULL,               -- twitter, facebook
    text TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL,
    fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    is_retweet BOOLEAN DEFAULT 0,
    has_image BOOLEAN DEFAULT 0,
    url TEXT,
    raw_json TEXT                         -- full API response for debugging
);

CREATE TABLE IF NOT EXISTS coarse_filter_results (
    post_id TEXT PRIMARY KEY REFERENCES raw_posts(id),
    score INTEGER NOT NULL,
    signals TEXT NOT NULL,                -- JSON: which signals matched
    passed BOOLEAN NOT NULL,
    evaluated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS extracted_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id TEXT NOT NULL REFERENCES raw_posts(id),
    code TEXT NOT NULL,
    server TEXT NOT NULL,
    reward_description TEXT,
    expiry_hint TEXT,
    expiry_parsed TIMESTAMP,              -- normalised expiry, nullable
    code_in_image BOOLEAN DEFAULT 0,
    confidence REAL,
    source_url TEXT,
    extracted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    published BOOLEAN DEFAULT 0,          -- whether posted to Twitter bot
    published_at TIMESTAMP,
    -- t_2b0f061a: cold-start baseline suppression. ``publish_state`` is the
    -- eligibility flag for the publish queue; values are:
    --   'new'                 — publishable (default; backwards-compatible
    --                            for all rows that pre-date this column)
    --   'baseline_suppressed' — must NEVER enter the publish queue. Used to
    --                            gate the first observed Bahamut snapshot
    --                            so legacy "always-on-the-thread" codes
    --                            (e.g. 5YRBRF9, GACHAGAMING1999) are not
    --                            republished as "New" on the bot's first
    --                            cycle after a fresh DB / checkpoint wipe.
    -- ``publish_suppressed_reason`` is a human-readable marker for the
    -- suppression (e.g. 'bahamut_cold_start_baseline') so operators can
    -- audit why a row is not appearing in the publish queue.
    publish_state TEXT NOT NULL DEFAULT 'new',
    publish_suppressed_reason TEXT NULL
);

-- Unique index for code-level dedup: same code + server only once.
-- t_a212d9d6 Fix #3: COLLATE NOCASE so case variants (``UP9VYKDG`` vs
-- ``up9vykdg``) collapse to the same canonical identity at the SQLite
-- layer. Without this the index is BINARY (case-sensitive) and two case
-- variants produce two rows AND two publication cycles. The
-- reconciler-side ``normalize_code`` / ``normalize_server`` already
-- collapses them before insert; the index enforces the same invariant
-- defensively.
CREATE UNIQUE INDEX IF NOT EXISTS idx_code_server ON extracted_codes(code COLLATE NOCASE, server COLLATE NOCASE);

-- ── extracted_code_provenance (t_a212d9d6 Fix #4) ─────────────────────────
-- Durable multi-source provenance for canonical ``extracted_codes`` rows.
-- The canonical row holds the HIGHEST-authority observation (e.g. official
-- Facebook for UP9VYKDG with expiry 2026/7/19 23:59); lower-authority
-- observations (e.g. Pocket Tactics confirming the same code) do NOT
-- overwrite the canonical row, but DO record their existence here so a
-- later cycle or audit can see "this code was independently observed by
-- N sources". One row per ``(extracted_codes.id, post_id)`` — multiple
-- observations of the same code from the same post collapse to one
-- provenance row (UNIQUE constraint).
CREATE TABLE IF NOT EXISTS extracted_code_provenance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code_id INTEGER NOT NULL REFERENCES extracted_codes(id),
    source_authority TEXT NOT NULL,            -- 'official' / 'public_wiki' / 'attributable_guide' / 'bahamut'
    post_id TEXT NOT NULL,                     -- raw_posts.id of the observing source
    post_url TEXT,                             -- raw_posts.url (denormalised for read convenience)
    observed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(code_id, post_id)
);
CREATE INDEX IF NOT EXISTS idx_provenance_code_id ON extracted_code_provenance(code_id);
CREATE INDEX IF NOT EXISTS idx_provenance_authority ON extracted_code_provenance(source_authority);
CREATE INDEX IF NOT EXISTS idx_raw_posts_server_created ON raw_posts(server, created_at);
CREATE INDEX IF NOT EXISTS idx_extracted_published ON extracted_codes(published, extracted_at);

-- ── publish_attempts ──────────────────────────────────────────────────────────
-- ``code_id`` is NOT NULL and references ``extracted_codes(id)``. The
-- cold-start health check status path (used when ``extracted_codes`` has
-- no real sample) deliberately does NOT write to this table (see
-- ``publisher/bluesky_bot.py::publish_health_check_status``) — the
-- no-synthetic-code contract forbids inserting a sentinel row with a
-- fabricated code_id, and the status stamp is intentionally an
-- audit-light path whose ground truth is the AT Protocol response or
-- the boolean return of the dry-run. ``code_id`` therefore stays NOT
-- NULL because no production path inserts NULL.
CREATE TABLE IF NOT EXISTS publish_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code_id INTEGER NOT NULL REFERENCES extracted_codes(id),
    dry_run BOOLEAN NOT NULL,
    request_text TEXT NOT NULL,
    status TEXT NOT NULL,
    http_status INTEGER,
    provider_post_id TEXT,
    response_excerpt TEXT,
    attempted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- ── Pipeline checkpoints ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS pipeline_checkpoints (
    source TEXT NOT NULL,
    account TEXT NOT NULL,
    server TEXT NOT NULL,
    cursor_type TEXT NOT NULL,
    cursor_value TEXT,
    cursor_json TEXT,
    last_seen_post_id TEXT,
    last_seen_created_at TIMESTAMP,
    last_seen_text_snippet TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (source, account, server)
);

-- ── Pipeline runs ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS pipeline_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    finished_at TIMESTAMP,
    status TEXT NOT NULL,
    posts_collected INTEGER DEFAULT 0,
    posts_new INTEGER DEFAULT 0,
    posts_coarse_passed INTEGER DEFAULT 0,
    llm_batches INTEGER DEFAULT 0,
    codes_inserted INTEGER DEFAULT 0,
    published_count INTEGER DEFAULT 0,
    error TEXT,
    source_unavailable TEXT
);

-- ── LLM extraction attempts ───────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS llm_extraction_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id TEXT NOT NULL REFERENCES raw_posts(id),
    batch_index INTEGER NOT NULL,
    prompt_excerpt TEXT,
    response_json TEXT,
    success BOOLEAN NOT NULL,
    error_message TEXT,
    tokens_used INTEGER,
    attempted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_llm_attempts_post ON llm_extraction_attempts(post_id);
CREATE INDEX IF NOT EXISTS idx_llm_attempts_age ON llm_extraction_attempts(attempted_at);

-- Durable completion for the generic direct-LLM extraction stage. Diagnostic
-- attempts above do not imply completion: this row is written only after the
-- extracted observations have been persisted successfully.
CREATE TABLE IF NOT EXISTS llm_post_completions (
    post_id TEXT PRIMARY KEY REFERENCES raw_posts(id),
    completed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_llm_completions_completed_at
    ON llm_post_completions(completed_at);

-- ── App-level key/value settings (t_f8b16b11 F3) ─────────────────────────────
-- Used for one-shot operator-facing markers (e.g. "first-run health check
-- has been published") that must survive container restarts but are not
-- domain data.
CREATE TABLE IF NOT EXISTS app_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
