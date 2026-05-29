-- ============================================
-- Foreman Service — Blueprint Execution Schema
-- Tables pour l'orchestration de projets autonomes
-- ============================================

-- Blueprints : project specifications submitted by the operator
CREATE TABLE IF NOT EXISTS foreman_blueprints (
    id              UUID            PRIMARY KEY DEFAULT gen_random_uuid(),
    title           VARCHAR(200)    NOT NULL,
    raw_markdown    TEXT            NOT NULL,
    parsed_goal     TEXT,
    parsed_constraints JSONB,
    parsed_acceptance JSONB,
    status          VARCHAR(20)     NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'planning', 'awaiting_approval',
                                      'approved', 'in_progress', 'completed',
                                      'failed', 'paused')),
    budget_usd      NUMERIC(10,2)   DEFAULT 10.00,
    cost_spent_usd  NUMERIC(10,2)   DEFAULT 0.00,
    git_branch      VARCHAR(100),
    created_at      TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    approved_at     TIMESTAMPTZ,
    completed_at    TIMESTAMPTZ,
    approved_by     VARCHAR(64),
    error_summary   TEXT
);

CREATE INDEX IF NOT EXISTS idx_foreman_blueprint_status ON foreman_blueprints(status);

-- Taches : etapes individuelles d'un Blueprint
CREATE TABLE IF NOT EXISTS foreman_tasks (
    id              UUID            PRIMARY KEY DEFAULT gen_random_uuid(),
    blueprint_id    UUID            NOT NULL REFERENCES foreman_blueprints(id),
    sequence_num    INTEGER         NOT NULL,
    title           VARCHAR(200)    NOT NULL,
    description     TEXT            NOT NULL,
    expected_files  JSONB,
    verification    JSONB,
    difficulty      VARCHAR(10)     DEFAULT 'medium'
                    CHECK (difficulty IN ('easy', 'medium', 'hard')),
    status          VARCHAR(20)     NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'in_progress', 'verifying',
                                      'completed', 'failed', 'skipped')),
    attempt_count   INTEGER         DEFAULT 0,
    max_attempts    INTEGER         DEFAULT 5,
    started_at      TIMESTAMPTZ,
    completed_at    TIMESTAMPTZ,
    git_commit_sha  VARCHAR(40),
    UNIQUE(blueprint_id, sequence_num)
);

CREATE INDEX IF NOT EXISTS idx_foreman_task_blueprint ON foreman_tasks(blueprint_id);
CREATE INDEX IF NOT EXISTS idx_foreman_task_status ON foreman_tasks(status);

-- Tentatives : log detaille de chaque execution
CREATE TABLE IF NOT EXISTS foreman_attempts (
    id              UUID            PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id         UUID            NOT NULL REFERENCES foreman_tasks(id),
    attempt_num     INTEGER         NOT NULL,
    prompt_sent     TEXT,
    prompt_tokens   INTEGER,
    completion_tokens INTEGER,
    model_used      VARCHAR(100),
    tool_calls      JSONB,
    verification_result JSONB,
    error_analysis  TEXT,
    cost_usd        NUMERIC(8,4)    DEFAULT 0,
    duration_ms     INTEGER,
    created_at      TIMESTAMPTZ     NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_foreman_attempt_task ON foreman_attempts(task_id);

-- Apprentissages : patterns d'erreur et solutions
CREATE TABLE IF NOT EXISTS foreman_learnings (
    id              UUID            PRIMARY KEY DEFAULT gen_random_uuid(),
    pattern_type    VARCHAR(50)     NOT NULL,
    error_signature TEXT            NOT NULL,
    context         TEXT,
    solution        TEXT,
    frequency       INTEGER         DEFAULT 1,
    last_seen       TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    created_at      TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    UNIQUE(pattern_type, error_signature)
);

CREATE INDEX IF NOT EXISTS idx_foreman_learning_pattern ON foreman_learnings(pattern_type);
CREATE INDEX IF NOT EXISTS idx_foreman_learning_freq ON foreman_learnings(frequency DESC);
