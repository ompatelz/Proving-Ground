-- Controls policy for unbound (inline-manifest) suites. A suite with no row here predates this
-- migration and is treated as 'waived' (backward compatible, reported as such). New imports
-- always get a row: 'required' (default) needs trusted gold/empty control runs before real agents
-- run; 'waived' is an explicit writer choice and can never produce verified controls.
CREATE TABLE suite_control_policy (
    suite_id text NOT NULL, version text NOT NULL,
    policy text NOT NULL CHECK (policy IN ('required', 'waived')),
    set_by text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (suite_id, version),
    FOREIGN KEY (suite_id, version) REFERENCES suites);
-- Gold full-file replacements for the server-run gold control. Never selected by read models.
CREATE TABLE suite_control_gold (
    suite_id text NOT NULL, version text NOT NULL, task_id text NOT NULL, replacements jsonb NOT NULL,
    PRIMARY KEY (suite_id, version, task_id),
    FOREIGN KEY (suite_id, version) REFERENCES suites);
CREATE TRIGGER suite_control_policy_immutable BEFORE UPDATE OR DELETE ON suite_control_policy FOR EACH ROW EXECUTE FUNCTION pg_forbid();
CREATE TRIGGER suite_control_gold_immutable BEFORE UPDATE OR DELETE ON suite_control_gold FOR EACH ROW EXECUTE FUNCTION pg_forbid();
