CREATE TABLE apollo_draft_reviews (
 id uuid PRIMARY KEY,
 source_task_id uuid NOT NULL REFERENCES tasks(id),
 snapshot jsonb NOT NULL,
 digest text NOT NULL CHECK(digest ~ '^[0-9a-f]{64}$'),
 decision text CHECK(decision IN ('approve','reject','changes_requested')),
 reason text,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 decided_at timestamptz
);
