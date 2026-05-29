-- ============================================
-- OpenClaw Integration  –  Audit Schema
-- ============================================

-- Primary audit trail for every action the agent attempts.
CREATE TABLE IF NOT EXISTS audit_log (
    id              BIGSERIAL       PRIMARY KEY,
    timestamp       TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    session_id      UUID,
    action_type     VARCHAR(50)     NOT NULL,
    action_level    VARCHAR(10)     NOT NULL CHECK (action_level IN ('GREEN', 'YELLOW', 'ORANGE', 'RED')),
    target_path     TEXT,
    ring_number     INTEGER         CHECK (ring_number BETWEEN 0 AND 3),
    content_hash    VARCHAR(64),
    content_preview TEXT,
    approved_by     VARCHAR(50),
    q_llm_intent    JSONB,
    execution_result VARCHAR(20)    CHECK (execution_result IN ('success', 'denied', 'error', 'queued', 'timeout')),
    error_message   TEXT,
    sender_id       VARCHAR(50),
    ip_source       VARCHAR(45),
    blocked         BOOLEAN         NOT NULL DEFAULT FALSE,
    reason          TEXT,
    details         JSONB
);

CREATE INDEX idx_audit_timestamp ON audit_log(timestamp);
CREATE INDEX idx_audit_level     ON audit_log(action_level);
CREATE INDEX idx_audit_red       ON audit_log(action_level) WHERE action_level = 'RED';
CREATE INDEX idx_audit_session   ON audit_log(session_id);

-- Anomaly counters (materialized view refreshed every 5 min)
CREATE TABLE IF NOT EXISTS anomaly_counters (
    id              SERIAL          PRIMARY KEY,
    rule_name       VARCHAR(100)    NOT NULL,
    window_start    TIMESTAMPTZ     NOT NULL,
    window_end      TIMESTAMPTZ     NOT NULL,
    count           INTEGER         NOT NULL DEFAULT 0,
    last_triggered  TIMESTAMPTZ
);

-- Approval queue backup (Redis is primary, this is for audit)
CREATE TABLE IF NOT EXISTS approval_log (
    id              BIGSERIAL       PRIMARY KEY,
    approval_id     UUID            NOT NULL UNIQUE,
    action_type     VARCHAR(50)     NOT NULL,
    target          TEXT,
    details_preview TEXT,
    status          VARCHAR(20)     CHECK (status IN ('pending', 'approved', 'rejected', 'expired')),
    created_at      TIMESTAMPTZ     NOT NULL DEFAULT NOW(),
    resolved_at     TIMESTAMPTZ,
    resolved_by     VARCHAR(50)
);

CREATE INDEX idx_approval_status  ON approval_log(status);
CREATE INDEX idx_approval_created ON approval_log(created_at);
