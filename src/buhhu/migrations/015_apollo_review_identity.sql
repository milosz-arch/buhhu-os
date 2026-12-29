-- Verified identity attached to actual Apollo review; synthetic BD ledger is unchanged.
CREATE TABLE apollo_review_identities (
 review_id uuid PRIMARY KEY REFERENCES apollo_draft_reviews(id),
 review_digest text NOT NULL CHECK(review_digest ~ '^[0-9a-f]{64}$'),
 mailbox_id text NOT NULL CHECK(length(mailbox_id) BETWEEN 1 AND 200),
 gmail_message_id text NOT NULL CHECK(length(gmail_message_id) BETWEEN 1 AND 200),
 apollo_message_id text NOT NULL UNIQUE CHECK(apollo_message_id ~ '^[0-9a-f]{24}$'),
 evidence jsonb NOT NULL CHECK(jsonb_typeof(evidence)='object'),
 evidence_sha256 text NOT NULL CHECK(evidence_sha256 ~ '^[0-9a-f]{64}$'),
 proof_kind text NOT NULL CHECK(proof_kind IN ('fixed_host_read','owner_diagnostic')),
 recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 UNIQUE(mailbox_id,gmail_message_id)
);
