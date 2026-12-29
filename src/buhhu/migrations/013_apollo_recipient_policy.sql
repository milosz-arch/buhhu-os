-- Local execution controls referencing existing Attio sync metadata, not CRM copies.
-- Synthetic BD tables and approvals remain unchanged.
CREATE TABLE apollo_company_controls (
 company_sync_key text PRIMARY KEY REFERENCES attio_sync_intents(request_key),
 workspace_id uuid NOT NULL,
 company_record_id uuid NOT NULL,
 UNIQUE(workspace_id,company_record_id),
 suppressed boolean NOT NULL DEFAULT false,
 reason text NOT NULL,
 updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE apollo_recipient_controls (
 person_sync_key text PRIMARY KEY REFERENCES attio_sync_intents(request_key),
 workspace_id uuid NOT NULL,
 person_record_id uuid NOT NULL,
 recipient text NOT NULL,
 UNIQUE(workspace_id,person_record_id),
 UNIQUE(workspace_id,recipient),
 company_sync_key text NOT NULL REFERENCES apollo_company_controls(company_sync_key),
 checks jsonb NOT NULL DEFAULT '{}' CHECK(jsonb_typeof(checks)='object'),
 valid_until timestamptz,
 suppressed boolean NOT NULL DEFAULT false,
 state text NOT NULL DEFAULT 'paused' CHECK(state IN ('active','paused','stopped','human_owned')),
 reason text NOT NULL,
 updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE apollo_review_recipients (
 review_id uuid PRIMARY KEY REFERENCES apollo_draft_reviews(id),
 person_sync_key text NOT NULL REFERENCES apollo_recipient_controls(person_sync_key),
 review_digest text NOT NULL CHECK(review_digest ~ '^[0-9a-f]{64}$'),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
