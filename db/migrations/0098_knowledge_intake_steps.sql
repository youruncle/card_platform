BEGIN;

ALTER TABLE knowledge_intake_batch ADD COLUMN IF NOT EXISTS step_plan_sha256 text
    CHECK (step_plan_sha256 ~ '^[a-f0-9]{64}$');

CREATE TABLE IF NOT EXISTS knowledge_intake_step (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    batch_id text NOT NULL REFERENCES knowledge_intake_batch(batch_id),
    step_key text NOT NULL,
    scope_key text NOT NULL,
    route text NOT NULL,
    stage text NOT NULL,
    input_sha256 text NOT NULL CHECK (input_sha256 ~ '^[a-f0-9]{64}$'),
    input jsonb NOT NULL,
    priority integer NOT NULL,
    max_attempts integer NOT NULL CHECK (max_attempts BETWEEN 1 AND 10),
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'retry_wait', 'succeeded', 'blocked', 'failed')),
    attempts integer NOT NULL DEFAULT 0,
    generation integer NOT NULL DEFAULT 0,
    generation_start_attempt integer NOT NULL DEFAULT 0,
    lease_token uuid,
    lease_expires_at timestamptz,
    available_at timestamptz NOT NULL DEFAULT now(),
    result jsonb,
    output_sha256 text CHECK (output_sha256 ~ '^[a-f0-9]{64}$'),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (batch_id, step_key),
    UNIQUE (batch_id, scope_key, route, stage, input_sha256),
    CHECK (attempts >= generation_start_attempt AND generation_start_attempt >= 0 AND generation >= 0),
    CHECK ((status = 'running' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
        OR (status <> 'running' AND lease_token IS NULL AND lease_expires_at IS NULL)),
    CHECK ((status = 'succeeded') = (output_sha256 IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS knowledge_intake_step_claim_idx
    ON knowledge_intake_step (batch_id, priority) WHERE status IN ('queued', 'retry_wait');
CREATE INDEX IF NOT EXISTS knowledge_intake_step_lease_idx
    ON knowledge_intake_step (batch_id, lease_expires_at) WHERE status = 'running';

CREATE TABLE IF NOT EXISTS knowledge_intake_step_dependency (
    batch_id text NOT NULL,
    step_key text NOT NULL,
    prerequisite_key text NOT NULL,
    PRIMARY KEY (batch_id, step_key, prerequisite_key),
    FOREIGN KEY (batch_id, step_key) REFERENCES knowledge_intake_step(batch_id, step_key),
    FOREIGN KEY (batch_id, prerequisite_key) REFERENCES knowledge_intake_step(batch_id, step_key),
    CHECK (step_key <> prerequisite_key)
);

CREATE TABLE IF NOT EXISTS knowledge_intake_step_attempt (
    step_id uuid NOT NULL REFERENCES knowledge_intake_step(id),
    attempt_number integer NOT NULL,
    generation integer NOT NULL,
    lease_token uuid NOT NULL UNIQUE,
    status text NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'succeeded', 'error', 'blocked', 'lease_expired')),
    result jsonb,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    PRIMARY KEY (step_id, attempt_number),
    CHECK ((status = 'running') = (finished_at IS NULL))
);

CREATE TABLE IF NOT EXISTS knowledge_intake_step_recovery (
    batch_id text NOT NULL,
    request_id text NOT NULL,
    step_key text NOT NULL,
    actor text NOT NULL,
    reason text NOT NULL,
    previous_status text NOT NULL CHECK (previous_status IN ('blocked', 'failed')),
    previous_attempts integer NOT NULL,
    generation integer NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (batch_id, request_id),
    FOREIGN KEY (batch_id, step_key) REFERENCES knowledge_intake_step(batch_id, step_key)
);

COMMIT;
