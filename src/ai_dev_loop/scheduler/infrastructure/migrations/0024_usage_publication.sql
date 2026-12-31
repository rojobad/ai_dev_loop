-- Phase 31.4: immutable historical usage publications. Candidate jobs are
-- never a public source. Rows store ids, revisions, counters, and diagnostic
-- codes only. They do not store prompts, patches, session ids, or source text.

CREATE TABLE scheduler_usage_publication_versions (
    revision_id TEXT NOT NULL PRIMARY KEY CHECK (length(revision_id) = 64),
    algorithm_version TEXT NOT NULL,
    proposal_digest TEXT NOT NULL CHECK (length(proposal_digest) = 64),
    input_digest TEXT NOT NULL CHECK (length(input_digest) = 64),
    base_revision TEXT NOT NULL CHECK (length(base_revision) = 64),
    attempt_set_digest TEXT NOT NULL CHECK (length(attempt_set_digest) = 64),
    previous_revision_id TEXT,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE scheduler_usage_publication_items (
    revision_id TEXT NOT NULL REFERENCES scheduler_usage_publication_versions(revision_id),
    attempt_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    provider TEXT,
    role TEXT,
    stage TEXT,
    classification TEXT NOT NULL,
    coverage TEXT,
    contribution_payload TEXT,
    original_payload TEXT NOT NULL,
    contribution_sha256 TEXT,
    original_sha256 TEXT NOT NULL CHECK (length(original_sha256) = 64),
    diagnostics TEXT NOT NULL,
    session_key TEXT,
    previous_attempt_id TEXT,
    configured_model TEXT,
    inference INTEGER NOT NULL DEFAULT 0 CHECK (inference IN (0, 1)),
    PRIMARY KEY (revision_id, attempt_id)
);

CREATE INDEX idx_usage_publication_items_run
    ON scheduler_usage_publication_items(revision_id, run_id, attempt_id);

CREATE TABLE scheduler_usage_publication_active (
    scope TEXT NOT NULL PRIMARY KEY CHECK (scope = 'all'),
    revision_id TEXT,
    previous_revision_id TEXT,
    generation INTEGER NOT NULL DEFAULT 0 CHECK (generation >= 0),
    updated_at TEXT NOT NULL
);

INSERT INTO scheduler_usage_publication_active(
    scope, revision_id, previous_revision_id, generation, updated_at
)
VALUES ('all', NULL, NULL, 0, '1970-01-01T00:00:00Z');

CREATE TABLE scheduler_usage_recalculate_jobs (
    job_id TEXT NOT NULL PRIMARY KEY CHECK (length(job_id) = 32),
    scope TEXT NOT NULL CHECK (scope = 'all'),
    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'stopped', 'conflict')),
    batch_size INTEGER NOT NULL CHECK (batch_size >= 1),
    max_attempts INTEGER NOT NULL CHECK (max_attempts >= 1),
    algorithm_version TEXT NOT NULL,
    expected_digest TEXT NOT NULL CHECK (length(expected_digest) = 64),
    input_digest TEXT NOT NULL CHECK (length(input_digest) = 64),
    proposal_digest TEXT NOT NULL CHECK (length(proposal_digest) = 64),
    base_revision TEXT NOT NULL CHECK (length(base_revision) = 64),
    attempt_set_digest TEXT NOT NULL CHECK (length(attempt_set_digest) = 64),
    selection_generation INTEGER NOT NULL CHECK (selection_generation >= 0),
    selection_revision TEXT,
    high_water INTEGER NOT NULL CHECK (high_water >= 0),
    snapshot_count INTEGER NOT NULL CHECK (snapshot_count >= 0),
    writer_token TEXT,
    writer_pid INTEGER,
    diagnostic_codes TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE scheduler_usage_recalculate_items (
    job_id TEXT NOT NULL REFERENCES scheduler_usage_recalculate_jobs(job_id),
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    attempt_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'candidate', 'conflict')),
    candidate_payload TEXT,
    diagnostic_codes TEXT NOT NULL,
    PRIMARY KEY (job_id, attempt_id),
    UNIQUE (job_id, ordinal)
);

CREATE INDEX idx_usage_recalculate_items_status
    ON scheduler_usage_recalculate_items(job_id, status, ordinal);

CREATE TABLE scheduler_usage_publication_receipts (
    receipt_id TEXT NOT NULL PRIMARY KEY CHECK (length(receipt_id) = 64),
    action TEXT NOT NULL CHECK (action IN ('publish', 'revert')),
    revision_id TEXT,
    previous_revision_id TEXT,
    proposal_digest TEXT NOT NULL CHECK (length(proposal_digest) = 64),
    job_id TEXT,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
