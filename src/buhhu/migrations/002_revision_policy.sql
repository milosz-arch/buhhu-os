-- A revision is a new task, not a dependency on a rejected/cancelled task.
-- One direct successor keeps duplicate revision requests from forking history.
ALTER TABLE tasks
    ADD COLUMN revision_of uuid REFERENCES tasks(id),
    ADD COLUMN revision_reason text,
    ADD CONSTRAINT one_revision_per_task UNIQUE (revision_of),
    ADD CONSTRAINT revision_not_self CHECK (revision_of <> id),
    ADD CONSTRAINT revision_metadata CHECK (
        (revision_of IS NULL AND revision_reason IS NULL) OR
        (revision_of IS NOT NULL AND revision_reason IS NOT NULL
         AND length(trim(revision_reason)) > 0)
    );
