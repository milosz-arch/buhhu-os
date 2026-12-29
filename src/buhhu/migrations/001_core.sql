CREATE TABLE agents (
    id text PRIMARY KEY CHECK (length(trim(id)) > 0),
    name text NOT NULL CHECK (length(trim(name)) > 0),
    department_id text NOT NULL CHECK (length(trim(department_id)) > 0),
    version text NOT NULL CHECK (length(trim(version)) > 0),
    capabilities jsonb NOT NULL CHECK (jsonb_typeof(capabilities) = 'array'),
    enabled boolean NOT NULL,
    allowed_actions jsonb NOT NULL CHECK (jsonb_typeof(allowed_actions) = 'array'),
    adapter text NOT NULL CHECK (length(trim(adapter)) > 0)
);

CREATE TABLE tasks (
    id uuid PRIMARY KEY,
    title text NOT NULL CHECK (length(trim(title)) > 0),
    description text NOT NULL,
    department_id text NOT NULL CHECK (length(trim(department_id)) > 0),
    owner_agent_id text REFERENCES agents(id),
    priority text NOT NULL CHECK (priority IN ('low', 'normal', 'high', 'urgent')),
    status text NOT NULL CHECK (status IN
        ('inbox', 'assigned', 'in_progress', 'blocked', 'waiting', 'review', 'done', 'cancelled')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    due_at timestamptz,
    requested_by text NOT NULL,
    result jsonb,
    evidence jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(evidence) = 'array'),
    approval text NOT NULL CHECK (approval IN ('not_required', 'pending', 'approved', 'rejected')),
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    CHECK (status <> 'done' OR approval IN ('not_required', 'approved'))
);

CREATE TABLE task_dependencies (
    task_id uuid NOT NULL REFERENCES tasks(id),
    dependency_id uuid NOT NULL REFERENCES tasks(id),
    PRIMARY KEY (task_id, dependency_id),
    CHECK (task_id <> dependency_id)
);

CREATE TABLE audit_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id uuid REFERENCES tasks(id),
    agent_id text REFERENCES agents(id),
    actor text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    kind text NOT NULL,
    previous_state text,
    next_state text NOT NULL,
    reason text NOT NULL CHECK (length(trim(reason)) > 0),
    task_version integer,
    details jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX audit_task_order ON audit_events(task_id, id);

-- One receipt per task, reused by retries. Successful receipts are immutable
-- through the service, including after review, completion or cancellation.
CREATE TABLE executions (
    task_id uuid PRIMARY KEY REFERENCES tasks(id),
    agent_id text NOT NULL REFERENCES agents(id),
    status text NOT NULL CHECK (status IN ('succeeded', 'failed')),
    attempts integer NOT NULL CHECK (attempts > 0),
    result jsonb,
    evidence jsonb,
    error_code text,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (status <> 'succeeded' OR (result IS NOT NULL AND evidence IS NOT NULL))
);
