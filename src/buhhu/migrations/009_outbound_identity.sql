-- Immutable observed identity, not a send approval or delivery receipt.
CREATE TABLE outbound_identity_observations (
 message_id uuid NOT NULL REFERENCES bd_messages(id),
 version integer NOT NULL CHECK(version>0),
 mailbox_id text NOT NULL,
 gmail_message_id text NOT NULL,
 evidence jsonb NOT NULL,
 routing_entry jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(message_id,version),
 UNIQUE(mailbox_id,gmail_message_id)
);
