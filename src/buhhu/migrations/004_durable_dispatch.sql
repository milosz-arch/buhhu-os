-- Extend the existing outbox. Sprint 1 approval grants remain synthetic only.
ALTER TABLE bd_outbox DROP CONSTRAINT bd_outbox_status_check;
ALTER TABLE bd_outbox ADD COLUMN dispatch_mode text NOT NULL DEFAULT 'legacy_simulation'
    CHECK (dispatch_mode IN ('legacy_simulation', 'async_rehearsal'));
ALTER TABLE bd_outbox ADD COLUMN attempt_token uuid;
ALTER TABLE bd_outbox ADD COLUMN claimed_at timestamptz;
ALTER TABLE bd_outbox ADD COLUMN lease_until timestamptz;
ALTER TABLE bd_outbox ADD COLUMN stop_requested boolean NOT NULL DEFAULT false;
ALTER TABLE bd_outbox ADD COLUMN reconciliation_source text;
ALTER TABLE bd_outbox ADD COLUMN updated_at timestamptz NOT NULL DEFAULT clock_timestamp();
ALTER TABLE bd_outbox ADD CONSTRAINT bd_outbox_status_check CHECK (
    (dispatch_mode = 'legacy_simulation' AND status IN ('pending','failed','simulated_sent')) OR
    (dispatch_mode = 'async_rehearsal' AND status IN
        ('prepared','dispatching','uncertain','simulated_accepted','simulated_sent','cancelled','confirmed_not_sent'))
);
ALTER TABLE bd_outbox ADD CONSTRAINT bd_outbox_attempt_check CHECK (
    dispatch_mode = 'legacy_simulation' OR
    (attempts = 0 AND attempt_token IS NULL AND status IN ('prepared','cancelled')) OR
    (attempts = 1 AND attempt_token IS NOT NULL AND claimed_at IS NOT NULL AND lease_until IS NOT NULL
        AND status IN ('dispatching','uncertain','simulated_accepted','simulated_sent','confirmed_not_sent'))
);
CREATE INDEX bd_outbox_recovery ON bd_outbox(lease_until)
    WHERE dispatch_mode = 'async_rehearsal' AND status = 'dispatching';
