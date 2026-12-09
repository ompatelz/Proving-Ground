-- Imported (pg-suite/1) suites bound to pinned execution plans. Gold/test material is stored in a
-- separate table that no read model selects. Controls attest an executable suite version.
CREATE TABLE bound_suites (
    suite_id text NOT NULL, version text NOT NULL, import_suite_hash text NOT NULL,
    tasks_hash text NOT NULL, bound_by text NOT NULL, scorer jsonb NOT NULL, provenance jsonb NOT NULL,
    task_count int NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (suite_id, version));
CREATE TABLE task_plans (
    suite_id text NOT NULL, version text NOT NULL, task_id text NOT NULL,
    plan jsonb NOT NULL, plan_hash text NOT NULL,
    PRIMARY KEY (suite_id, version, task_id),
    FOREIGN KEY (suite_id, version) REFERENCES bound_suites);
CREATE TABLE task_hidden (
    suite_id text NOT NULL, version text NOT NULL, task_id text NOT NULL,
    gold_patch text, test_patch text, test_files jsonb NOT NULL,
    PRIMARY KEY (suite_id, version, task_id),
    FOREIGN KEY (suite_id, version) REFERENCES bound_suites);
-- Append-only attempt history. "attested" means a writer pointed at runs whose outcomes fit the
-- role; nothing here proves the submissions really were the gold patch / an empty patch.
CREATE TABLE suite_controls (
    attempt_id bigserial PRIMARY KEY,
    suite_id text NOT NULL, version text NOT NULL, kind text NOT NULL CHECK (kind IN ('gold', 'empty')),
    run_id text NOT NULL REFERENCES runs, passed boolean NOT NULL, detail jsonb NOT NULL,
    attested_by text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (suite_id, version) REFERENCES suites);
CREATE TRIGGER bound_suites_immutable BEFORE UPDATE OR DELETE ON bound_suites FOR EACH ROW EXECUTE FUNCTION pg_forbid();
CREATE TRIGGER task_plans_immutable BEFORE UPDATE OR DELETE ON task_plans FOR EACH ROW EXECUTE FUNCTION pg_forbid();
CREATE TRIGGER task_hidden_immutable BEFORE UPDATE OR DELETE ON task_hidden FOR EACH ROW EXECUTE FUNCTION pg_forbid();
CREATE TRIGGER suite_controls_immutable BEFORE UPDATE OR DELETE ON suite_controls FOR EACH ROW EXECUTE FUNCTION pg_forbid();
