-- R1999 Code Bot — SQLite Schema (compatible with Python v2 production DB)

CREATE TABLE IF NOT EXISTS raw_posts (
    id TEXT PRIMARY KEY,
    server TEXT NOT NULL,
    account TEXT NOT NULL,
    platform TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL,
    fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    is_retweet BOOLEAN DEFAULT 0,
    has_image BOOLEAN DEFAULT 0,
    url TEXT,
    raw_json TEXT,
    baseline_suppressed_reason TEXT NULL,
    ingested_run_id INTEGER NULL
);

CREATE TABLE IF NOT EXISTS coarse_filter_results (
    post_id TEXT PRIMARY KEY REFERENCES raw_posts(id),
    score INTEGER NOT NULL,
    signals TEXT NOT NULL,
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
    expiry_parsed TIMESTAMP,
    code_in_image BOOLEAN DEFAULT 0,
    confidence REAL,
    source_url TEXT,
    extracted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    published BOOLEAN DEFAULT 0,
    published_at TIMESTAMP,
    publish_state TEXT NOT NULL DEFAULT 'new',
    publish_suppressed_reason TEXT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_code_server ON extracted_codes(code COLLATE NOCASE, server COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS extracted_code_provenance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code_id INTEGER NOT NULL REFERENCES extracted_codes(id),
    source_authority TEXT NOT NULL,
    post_id TEXT NOT NULL,
    post_url TEXT,
    observed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(code_id, post_id)
);

CREATE INDEX IF NOT EXISTS idx_provenance_code_id ON extracted_code_provenance(code_id);
CREATE INDEX IF NOT EXISTS idx_provenance_authority ON extracted_code_provenance(source_authority);
CREATE INDEX IF NOT EXISTS idx_raw_posts_server_created ON raw_posts(server, created_at);
CREATE INDEX IF NOT EXISTS idx_extracted_published ON extracted_codes(published, extracted_at);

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

CREATE TABLE IF NOT EXISTS llm_post_completions (
    post_id TEXT PRIMARY KEY REFERENCES raw_posts(id),
    completed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_llm_completions_completed_at ON llm_post_completions(completed_at);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
