-- Provider evidence, not a second CRM/task/approval model. Core owns work items.
CREATE TABLE inbound_messages (
    event_key text PRIMARY KEY CHECK (event_key ~ '^gmail-inbound:[0-9a-f]{64}$'),
    provider text NOT NULL CHECK (provider = 'gmail'),
    mailbox_id text NOT NULL CHECK (length(mailbox_id) BETWEEN 1 AND 200),
    provider_message_id text NOT NULL CHECK (length(provider_message_id) BETWEEN 1 AND 200),
    thread_id text,
    raw_sha256 text NOT NULL CHECK (raw_sha256 ~ '^[0-9a-f]{64}$'),
    raw_message bytea NOT NULL CHECK (octet_length(raw_message) <= 2097152),
    preparation_status text NOT NULL CHECK (preparation_status IN ('awaiting_matching','parse_rejected')),
    parse_error text,
    warnings jsonb NOT NULL CHECK (jsonb_typeof(warnings) = 'array'),
    task_id uuid NOT NULL UNIQUE REFERENCES tasks(id),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (provider, mailbox_id, provider_message_id),
    CHECK ((preparation_status = 'parse_rejected') = (parse_error IS NOT NULL))
);
CREATE TABLE inbound_content_conflicts (
    event_key text NOT NULL CHECK (event_key ~ '^gmail-inbound:[0-9a-f]{64}$'),
    fingerprint text NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
    mailbox_id text NOT NULL,
    observed_hashes jsonb NOT NULL CHECK (jsonb_typeof(observed_hashes) = 'array'),
    task_id uuid NOT NULL UNIQUE REFERENCES tasks(id),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (event_key, fingerprint)
);
