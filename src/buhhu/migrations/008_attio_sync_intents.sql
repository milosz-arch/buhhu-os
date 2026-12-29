-- Attio CRM create-or-link synchronization execution metadata, linked to Core tasks and audit.
-- Strictly metadata: does not duplicate CRM entities or introduce a parallel approval queue.
CREATE TABLE attio_sync_intents (
    request_key text PRIMARY KEY CHECK (length(request_key) BETWEEN 1 AND 200),
    task_id uuid NOT NULL UNIQUE REFERENCES tasks(id),
    source_task_id uuid NOT NULL REFERENCES tasks(id),
    workspace_id uuid NOT NULL,
    object_id uuid NOT NULL,
    object_slug text NOT NULL CHECK (object_slug IN ('companies', 'people')),
    natural_key text NOT NULL CHECK (length(natural_key) BETWEEN 1 AND 254),
    target jsonb NOT NULL CHECK (jsonb_typeof(target) = 'object'),
    target_sha256 text NOT NULL CHECK (target_sha256 ~ '^[0-9a-f]{64}$'),
    status text NOT NULL CHECK (status IN ('prepared', 'attempting', 'linked', 'uncertain')),
    attempt_token uuid,
    receipt jsonb CHECK (receipt IS NULL OR jsonb_typeof(receipt) = 'object'),
    reconciliation_source text CHECK (reconciliation_source IS NULL OR length(reconciliation_source) <= 200),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((status = 'prepared' AND attempt_token IS NULL AND receipt IS NULL)
        OR (status IN ('attempting', 'uncertain') AND attempt_token IS NOT NULL AND receipt IS NULL)
        OR (status = 'linked' AND attempt_token IS NOT NULL AND receipt IS NOT NULL))
);

-- Unique constraint backing concurrency correctness: scoped strictly to workspace_id, object_id, and natural_key.
-- Ensures multi-workspace independence and prevents two different request keys racing to bind the same entity.
CREATE UNIQUE INDEX attio_sync_intents_natural_identity_uniq
    ON attio_sync_intents (workspace_id, object_id, natural_key);

-- Readback attempts retain their start order; older observations cannot overwrite newer outcomes.
CREATE TABLE attio_sync_observations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    request_key text NOT NULL REFERENCES attio_sync_intents(request_key),
    attempt_token uuid NOT NULL,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    completed_at timestamptz,
    result jsonb,
    CHECK ((completed_at IS NULL AND result IS NULL)
        OR (completed_at IS NOT NULL AND result IS NOT NULL AND jsonb_typeof(result) = 'object'))
);
CREATE INDEX attio_sync_observations_latest ON attio_sync_observations(request_key, id DESC);

