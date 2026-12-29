-- Explicit owner release grant; draft review alone is not sending authority.
CREATE TABLE apollo_send_grants (
 review_id uuid PRIMARY KEY REFERENCES apollo_draft_reviews(id),
 review_digest text NOT NULL,
 owner_id text NOT NULL,
 expires_at timestamptz NOT NULL,
 revoked_at timestamptz,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
