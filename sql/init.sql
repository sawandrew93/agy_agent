-- Unified Helpdesk AI Knowledge Base & Triage State (Postgres + pgvector)
-- Embedding dimension defaults to 1024 for bge-m3.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS kb_articles (
    id                  BIGSERIAL PRIMARY KEY,
    external_key        TEXT UNIQUE,                -- e.g. "ticket:1234" or cluster slug for idempotent upserts
    title               TEXT NOT NULL,
    problem_summary     TEXT NOT NULL,
    symptoms_keywords   TEXT[] NOT NULL DEFAULT '{}',
    root_cause          TEXT NOT NULL DEFAULT '',
    resolution_steps    TEXT NOT NULL,
    team_id             INTEGER,
    team_name           TEXT,
    module_key          TEXT,
    resolved_by_user_id INTEGER,
    resolved_by_name    TEXT,
    source_ticket_ids   INTEGER[] NOT NULL DEFAULT '{}',
    frequency           INTEGER NOT NULL DEFAULT 1,
    status              TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'approved', 'archived')),
    search_text         TEXT NOT NULL,
    search_tsv          TSVECTOR GENERATED ALWAYS AS (to_tsvector('simple', coalesce(search_text, ''))) STORED,
    embedding           VECTOR(1024),
    resolved_at         TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_kb_articles_status ON kb_articles (status);
CREATE INDEX IF NOT EXISTS idx_kb_articles_team ON kb_articles (team_id);
CREATE INDEX IF NOT EXISTS idx_kb_articles_module ON kb_articles (module_key);
CREATE INDEX IF NOT EXISTS idx_kb_articles_tsv ON kb_articles USING GIN (search_tsv);
CREATE INDEX IF NOT EXISTS idx_kb_articles_embedding
    ON kb_articles USING hnsw (embedding vector_cosine_ops);

CREATE TABLE IF NOT EXISTS triage_runs (
    id                  BIGSERIAL PRIMARY KEY,
    odoo_ticket_id      INTEGER NOT NULL UNIQUE,
    ticket_name         TEXT NOT NULL DEFAULT '',
    detected_module     TEXT,
    routing_method      TEXT NOT NULL,              -- 'keyword_override' | 'module_rule' | 'historical_ai' | 'unassigned'
    predicted_team_id   INTEGER,
    predicted_user_id   INTEGER,
    confidence          DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    routing_reason      TEXT NOT NULL DEFAULT '',
    cited_kb_ids        BIGINT[] NOT NULL DEFAULT '{}',
    log_note_html       TEXT NOT NULL DEFAULT '',
    posted_message_id   INTEGER,
    applied_team        BOOLEAN NOT NULL DEFAULT FALSE,
    applied_user        BOOLEAN NOT NULL DEFAULT FALSE,
    dry_run             BOOLEAN NOT NULL DEFAULT TRUE,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS kb_gaps (
    id                  BIGSERIAL PRIMARY KEY,
    odoo_ticket_id      INTEGER NOT NULL UNIQUE,
    gap_type            TEXT NOT NULL CHECK (gap_type IN ('NO_GAP', 'KB_MISSING', 'KB_OUTDATED', 'ROUTING_FIX')),
    ai_note_summary     TEXT NOT NULL DEFAULT '',
    human_reply_summary TEXT NOT NULL DEFAULT '',
    predicted_team_id   INTEGER,
    predicted_user_id   INTEGER,
    actual_team_id      INTEGER,
    actual_user_id      INTEGER,
    suggested_title     TEXT,
    suggested_resolution TEXT,
    suggested_module    TEXT,
    target_kb_id        BIGINT REFERENCES kb_articles(id) ON DELETE SET NULL,
    status              TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'dismissed')),
    reviewed_by         TEXT,
    reviewed_at         TIMESTAMPTZ,
    gchat_message_name  TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_kb_gaps_status ON kb_gaps (status);

CREATE TABLE IF NOT EXISTS ingestion_checkpoints (
    source_name         TEXT PRIMARY KEY,
    last_ticket_id      INTEGER NOT NULL DEFAULT 0,
    last_write_date     TEXT,
    total_ingested      INTEGER NOT NULL DEFAULT 0,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
