CREATE TABLE apollo_send_attempts (
 review_id uuid PRIMARY KEY REFERENCES apollo_draft_reviews(id),
 apollo_message_id text NOT NULL UNIQUE,
 review_digest text NOT NULL,
 attempt_token uuid NOT NULL,
 status text NOT NULL CHECK(status IN ('attempting','held','uncertain','accepted','completed','failed')),
 updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
