-- Optional scorer-rerun observations. The first score stays the authoritative result (results);
-- these append-only rows record extra scoring passes of the same submission, written in the same
-- transaction as that result (so a fenced or retried attempt can leave none behind).
CREATE TABLE scorer_reruns (
    trial_id text NOT NULL REFERENCES trials, attempt_no int NOT NULL,
    rerun_no int NOT NULL CHECK (rerun_no BETWEEN 1 AND 3),
    outcome text NOT NULL CHECK (outcome IN
        ('completed', 'infra_error', 'scorer_timeout', 'invalid_submission', 'scorer_error')),
    resolved boolean, cases jsonb NOT NULL,
    cases_digest text NOT NULL,   -- sha256 over the unredacted (name, status) pairs
    redacted boolean NOT NULL,    -- cases/detail were redacted before retention
    environment text NOT NULL,    -- scorer image | resolved image id | runner hash at scoring time
    detail text NOT NULL, duration_ms bigint NOT NULL CHECK (duration_ms >= 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (trial_id, rerun_no),
    FOREIGN KEY (trial_id, attempt_no) REFERENCES attempts);
CREATE TRIGGER scorer_reruns_immutable BEFORE UPDATE OR DELETE ON scorer_reruns FOR EACH ROW EXECUTE FUNCTION pg_forbid();
