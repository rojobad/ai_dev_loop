-- Freeze the activation boundary, including attempts awaiting historical import.
CREATE TABLE scheduler_codex_usage_legacy (attempt_id TEXT PRIMARY KEY NOT NULL);
INSERT INTO scheduler_codex_usage_legacy
    SELECT attempt_id FROM scheduler_attempts WHERE component IN ('codex','codex_implementer');

-- Negative evidence for freshness only. This never binds or resumes an agent.
CREATE TABLE scheduler_codex_usage_identities (
    attempt_id TEXT PRIMARY KEY NOT NULL,
    session_key TEXT NOT NULL CHECK(length(session_key) = 64)
);
CREATE INDEX idx_codex_identity_session ON scheduler_codex_usage_identities(session_key, attempt_id);

CREATE TABLE scheduler_codex_usage_boundaries (
    boundary_id TEXT PRIMARY KEY NOT NULL CHECK(length(boundary_id) = 64),
    attempt_id TEXT NOT NULL,
    session_key TEXT,
    previous_attempt_id TEXT,
    payload TEXT NOT NULL
);
CREATE INDEX idx_codex_boundary_session ON scheduler_codex_usage_boundaries(session_key, attempt_id);
CREATE INDEX idx_codex_boundary_previous ON scheduler_codex_usage_boundaries(previous_attempt_id);
CREATE TABLE scheduler_codex_usage_revisions (
    revision_id TEXT PRIMARY KEY NOT NULL CHECK(length(revision_id) = 64),
    boundary_id TEXT NOT NULL REFERENCES scheduler_codex_usage_boundaries(boundary_id),
    payload TEXT NOT NULL
);
CREATE INDEX idx_codex_revision_boundary ON scheduler_codex_usage_revisions(boundary_id);
CREATE TABLE scheduler_codex_usage_active (
    attempt_id TEXT PRIMARY KEY NOT NULL,
    revision_id TEXT NOT NULL REFERENCES scheduler_codex_usage_revisions(revision_id)
);
