-- Optional scorer-rerun observations. The first score stays the authoritative result (results);
-- these append-only rows record extra scoring passes of the same submission to expose scorer flakiness.
CREATE TABLE scorer_reruns (
    trial_id text NOT NULL REFERENCES trials, rerun_no int NOT NULL CHECK (rerun_no BETWEEN 1 AND 3),
    outcome text NOT NULL, resolved boolean, cases jsonb NOT NULL, detail text NOT NULL,
    duration_ms bigint NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (trial_id, rerun_no));
CREATE TRIGGER scorer_reruns_immutable BEFORE UPDATE OR DELETE ON scorer_reruns FOR EACH ROW EXECUTE FUNCTION pg_forbid();
