-- Readback attempts retain their start order; a late old result cannot hide a newer read.
CREATE TABLE apollo_finish_observations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    request_key text NOT NULL REFERENCES apollo_finish_intents(request_key),
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    completed_at timestamptz,
    result jsonb,
    CHECK ((completed_at IS NULL AND result IS NULL)
        OR (completed_at IS NOT NULL AND result IS NOT NULL AND jsonb_typeof(result)='object'))
);
CREATE INDEX apollo_finish_observations_latest ON apollo_finish_observations(request_key,id DESC);
