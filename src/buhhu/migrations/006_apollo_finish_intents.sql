-- Provider command execution metadata, linked to existing Core work/audit.
-- Not a new task, CRM, approval or outbound email queue.
CREATE TABLE apollo_finish_intents (
    request_key text PRIMARY KEY CHECK (length(request_key) BETWEEN 1 AND 200),
    task_id uuid NOT NULL UNIQUE REFERENCES tasks(id),
    source_task_id uuid NOT NULL REFERENCES tasks(id),
    target jsonb NOT NULL CHECK (jsonb_typeof(target)='object'),
    target_sha256 text NOT NULL CHECK (target_sha256 ~ '^[0-9a-f]{64}$'),
    status text NOT NULL CHECK (status IN ('prepared','attempting','requested','uncertain')),
    attempt_token uuid,
    job_id text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((status='prepared' AND attempt_token IS NULL AND job_id IS NULL)
        OR (status IN ('attempting','uncertain') AND attempt_token IS NOT NULL AND job_id IS NULL)
        OR (status='requested' AND attempt_token IS NOT NULL AND job_id IS NOT NULL AND job_id ~ '^[0-9a-f]{24}$'))
);
