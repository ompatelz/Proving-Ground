CREATE TABLE policies (
    policy_id text PRIMARY KEY, digest text NOT NULL, policy jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE comparisons (
    comparison_id text PRIMARY KEY, request_id text NOT NULL UNIQUE, request_hash text NOT NULL,
    base_run_id text NOT NULL REFERENCES runs, candidate_run_id text NOT NULL REFERENCES runs,
    matched_set_hash text NOT NULL, confidence double precision NOT NULL, params jsonb NOT NULL,
    analysis jsonb NOT NULL, mde jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE gate_checks (
    comparison_id text NOT NULL REFERENCES comparisons, policy_id text NOT NULL REFERENCES policies,
    policy_digest text NOT NULL, analysis jsonb NOT NULL, gate jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (comparison_id, policy_id, policy_digest));
CREATE TRIGGER policies_immutable BEFORE UPDATE OR DELETE ON policies FOR EACH ROW EXECUTE FUNCTION pg_forbid();
CREATE TRIGGER comparisons_immutable BEFORE UPDATE OR DELETE ON comparisons FOR EACH ROW EXECUTE FUNCTION pg_forbid();
CREATE TRIGGER gate_checks_immutable BEFORE UPDATE OR DELETE ON gate_checks FOR EACH ROW EXECUTE FUNCTION pg_forbid();
