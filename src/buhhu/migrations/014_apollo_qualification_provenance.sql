-- Provenance of owner-reviewed agent assessment, not another approval queue.
ALTER TABLE apollo_recipient_controls
 ADD COLUMN qualification_task_id uuid REFERENCES tasks(id),
 ADD COLUMN qualification_fingerprint text CHECK(qualification_fingerprint IS NULL OR qualification_fingerprint ~ '^[0-9a-f]{64}$'),
 ADD CONSTRAINT apollo_qualification_provenance_pair CHECK((qualification_task_id IS NULL)=(qualification_fingerprint IS NULL));
