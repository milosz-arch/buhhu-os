-- Sprint 1 is permanently synthetic. No live transport or recruitment roles.
CREATE TABLE bd_research_requests (
    event_id text PRIMARY KEY,
    fixture_key text NOT NULL,
    task_id uuid NOT NULL UNIQUE REFERENCES tasks(id)
);
CREATE TABLE bd_companies (
    id uuid PRIMARY KEY,
    domain text NOT NULL UNIQUE CHECK (domain LIKE '%.invalid'),
    name text NOT NULL CHECK (length(trim(name)) > 0),
    research jsonb NOT NULL CHECK (research->>'synthetic' = 'true'),
    priority text NOT NULL DEFAULT 'watch' CHECK (priority IN ('watch','research','prepare')),
    priority_reason text,
    status text NOT NULL DEFAULT 'researched' CHECK (status IN
        ('researched','prioritized','contacted','engaged','meeting','terms_pending','client','suppressed','human_owned')),
    suppressed boolean NOT NULL DEFAULT false,
    suppression_reason text,
    version integer NOT NULL DEFAULT 1,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE bd_research_sources (
    task_id uuid PRIMARY KEY REFERENCES tasks(id),
    company_id uuid NOT NULL REFERENCES bd_companies(id),
    result jsonb NOT NULL,
    evidence jsonb NOT NULL,
    captured_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE bd_contacts (
    id uuid PRIMARY KEY,
    company_id uuid NOT NULL REFERENCES bd_companies(id),
    email text NOT NULL UNIQUE CHECK (email LIKE '%@%.invalid'),
    name text NOT NULL,
    role text NOT NULL,
    provenance jsonb NOT NULL,
    checks jsonb NOT NULL DEFAULT '{}',
    eligibility_until timestamptz,
    suppressed boolean NOT NULL DEFAULT false
);
CREATE TABLE bd_sequences (
    id uuid PRIMARY KEY,
    company_id uuid NOT NULL REFERENCES bd_companies(id),
    contact_id uuid NOT NULL REFERENCES bd_contacts(id),
    status text NOT NULL CHECK (status IN ('active','paused','stopped')),
    reason text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE UNIQUE INDEX bd_one_active_company_sequence ON bd_sequences(company_id)
    WHERE status IN ('active','paused');
CREATE TABLE bd_messages (
    id uuid PRIMARY KEY,
    company_id uuid NOT NULL REFERENCES bd_companies(id),
    contact_id uuid NOT NULL REFERENCES bd_contacts(id),
    sequence_id uuid REFERENCES bd_sequences(id),
    kind text NOT NULL CHECK (kind IN ('cold','reply','followup','terms')),
    version integer NOT NULL DEFAULT 1,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN
        ('pending','approved','rejected','changes_requested','simulated_sent'))
);
CREATE TABLE bd_message_versions (
    message_id uuid NOT NULL REFERENCES bd_messages(id),
    version integer NOT NULL,
    payload jsonb NOT NULL,
    digest text NOT NULL,
    task_id uuid NOT NULL UNIQUE REFERENCES tasks(id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (message_id, version)
);
CREATE TABLE bd_approvals (
    message_id uuid NOT NULL,
    version integer NOT NULL,
    task_id uuid NOT NULL REFERENCES tasks(id),
    digest text NOT NULL,
    recipient text NOT NULL,
    action text NOT NULL CHECK (action IN ('email.simulate_send','terms.simulate_dispatch')),
    owner_id text NOT NULL,
    expires_at timestamptz NOT NULL,
    approved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (message_id, version),
    FOREIGN KEY (message_id, version) REFERENCES bd_message_versions(message_id, version)
);
CREATE TABLE bd_actions (
    task_id uuid PRIMARY KEY REFERENCES tasks(id),
    company_id uuid NOT NULL REFERENCES bd_companies(id),
    action_key text NOT NULL UNIQUE,
    kind text NOT NULL,
    owner_id text NOT NULL,
    source jsonb NOT NULL
);
CREATE TABLE bd_notifications (
    id uuid PRIMARY KEY,
    task_id uuid NOT NULL REFERENCES tasks(id),
    channel text NOT NULL CHECK (channel IN ('iphone','email')),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN
        ('pending','failed','simulated_delivered','resolved')),
    attempts integer NOT NULL DEFAULT 0,
    preview text NOT NULL,
    target text NOT NULL,
    UNIQUE (task_id, channel)
);
CREATE TABLE bd_outbox (
    message_id uuid NOT NULL,
    version integer NOT NULL,
    transport_key text NOT NULL UNIQUE,
    payload jsonb NOT NULL,
    digest text NOT NULL,
    status text NOT NULL CHECK (status IN ('pending','failed','simulated_sent')),
    attempts integer NOT NULL DEFAULT 0,
    receipt jsonb,
    error_code text,
    PRIMARY KEY (message_id, version),
    FOREIGN KEY (message_id, version) REFERENCES bd_message_versions(message_id, version)
);
CREATE TABLE bd_events (
    event_id text PRIMARY KEY,
    company_id uuid NOT NULL REFERENCES bd_companies(id),
    kind text NOT NULL,
    request_hash text NOT NULL,
    response jsonb,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE bd_audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id uuid NOT NULL REFERENCES bd_companies(id),
    actor text NOT NULL,
    kind text NOT NULL,
    previous_state text,
    next_state text NOT NULL,
    reason text NOT NULL CHECK (length(trim(reason)) > 0),
    details jsonb NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX bd_audit_company ON bd_audit(company_id,id);
CREATE TABLE bd_meetings (
    id uuid PRIMARY KEY,
    company_id uuid NOT NULL REFERENCES bd_companies(id),
    contact_id uuid NOT NULL REFERENCES bd_contacts(id),
    kind text NOT NULL CHECK (kind IN ('intro','review')),
    duration_minutes integer NOT NULL CHECK (duration_minutes IN (30,45)),
    starts_at timestamptz NOT NULL,
    status text NOT NULL CHECK (status IN ('booked','held','cancelled')),
    acceptance_evidence text NOT NULL,
    notes jsonb,
    notes_source text
);
CREATE TABLE bd_terms (
    id uuid PRIMARY KEY,
    company_id uuid NOT NULL REFERENCES bd_companies(id),
    meeting_id uuid NOT NULL REFERENCES bd_meetings(id),
    message_id uuid NOT NULL UNIQUE REFERENCES bd_messages(id),
    version integer NOT NULL DEFAULT 1,
    document jsonb NOT NULL,
    digest text NOT NULL,
    status text NOT NULL DEFAULT 'draft' CHECK (status IN
        ('draft','sent','accepted','rejected','negotiating')),
    acceptance_evidence text
);
CREATE TABLE bd_operations_clients (
    id uuid PRIMARY KEY,
    company_id uuid NOT NULL UNIQUE REFERENCES bd_companies(id),
    accepted_terms_id uuid NOT NULL REFERENCES bd_terms(id),
    intake_task_id uuid NOT NULL UNIQUE REFERENCES tasks(id),
    status text NOT NULL DEFAULT 'company_intake_pending' CHECK (status = 'company_intake_pending'),
    recruitment_active boolean NOT NULL DEFAULT false CHECK (NOT recruitment_active),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
