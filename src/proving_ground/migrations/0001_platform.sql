-- Platform schema v1. Money is integer micro-USD. Immutability is enforced by triggers.
CREATE TABLE suites (
    suite_id text NOT NULL, version text NOT NULL, suite_hash text NOT NULL,
    provenance jsonb NOT NULL, task_count int NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (suite_id, version));
CREATE TABLE suite_tasks (
    suite_id text NOT NULL, version text NOT NULL, task_id text NOT NULL,
    task_hash text NOT NULL, manifest text NOT NULL,
    PRIMARY KEY (suite_id, version, task_id),
    FOREIGN KEY (suite_id, version) REFERENCES suites);
CREATE TABLE agents (
    agent_id text PRIMARY KEY, name text NOT NULL, version text NOT NULL,
    adapter text NOT NULL CHECK (adapter IN ('mock', 'naive', 'anvil')),
    image text NOT NULL, config jsonb NOT NULL, model text NOT NULL, source_revision text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(), UNIQUE (name, version));
CREATE TABLE runs (
    run_id text PRIMARY KEY, request_id text NOT NULL UNIQUE, request_hash text NOT NULL,
    label text NOT NULL, cache_identity text, definition_hash text NOT NULL,
    agent_id text NOT NULL REFERENCES agents, suite_id text NOT NULL, suite_version text NOT NULL,
    spec jsonb NOT NULL, concurrency int NOT NULL CHECK (concurrency BETWEEN 1 AND 64),
    timeout_s int NOT NULL, max_attempts int NOT NULL CHECK (max_attempts BETWEEN 1 AND 10),
    run_cost_cap_micro bigint NOT NULL CHECK (run_cost_cap_micro >= 0),
    reserved_micro bigint NOT NULL DEFAULT 0 CHECK (reserved_micro >= 0),
    spent_micro bigint NOT NULL DEFAULT 0 CHECK (spent_micro >= 0),
    cancel_requested boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (suite_id, suite_version) REFERENCES suites);
CREATE TABLE trials (
    trial_id text PRIMARY KEY, identity text NOT NULL,
    run_id text NOT NULL REFERENCES runs, task_id text NOT NULL, task_hash text NOT NULL,
    seed int NOT NULL CHECK (seed >= 0),
    status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'completed',
        'agent_timeout', 'agent_budget_exceeded', 'agent_error', 'scorer_error', 'infra_error',
        'cancelled')),
    attempt_count int NOT NULL DEFAULT 0, lease_token text, lease_expires_at timestamptz,
    worker_id text, queued_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, task_id, seed));
CREATE INDEX runs_cache ON runs (cache_identity) WHERE cache_identity IS NOT NULL;
CREATE INDEX trials_claim ON trials (status, queued_at);
CREATE TABLE attempts (
    trial_id text NOT NULL REFERENCES trials, attempt_no int NOT NULL, worker_id text NOT NULL,
    status text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'lease_expired',
        'infra_error', 'finished')),
    detail text NOT NULL DEFAULT '', started_at timestamptz NOT NULL DEFAULT now(),
    ended_at timestamptz, PRIMARY KEY (trial_id, attempt_no));
-- One authoritative result per trial; the primary key is the idempotency guarantee.
CREATE TABLE results (
    trial_id text PRIMARY KEY REFERENCES trials, attempt_no int NOT NULL,
    status text NOT NULL, resolved boolean, cases jsonb NOT NULL, detail text NOT NULL,
    cost_micro bigint NOT NULL, tokens_in bigint NOT NULL, tokens_out bigint NOT NULL,
    duration_ms bigint NOT NULL, provenance jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE artifacts (
    trial_id text NOT NULL REFERENCES trials, attempt_no int NOT NULL, kind text NOT NULL,
    sha256 text NOT NULL, size int NOT NULL, content bytea NOT NULL,
    PRIMARY KEY (trial_id, attempt_no, kind));
CREATE TABLE trial_budgets (
    trial_id text PRIMARY KEY REFERENCES trials,
    token_cap bigint NOT NULL, cost_cap_micro bigint NOT NULL,
    reserved_tokens bigint NOT NULL DEFAULT 0, used_tokens bigint NOT NULL DEFAULT 0,
    reserved_micro bigint NOT NULL DEFAULT 0, spent_micro bigint NOT NULL DEFAULT 0,
    tokens_in bigint NOT NULL DEFAULT 0, tokens_out bigint NOT NULL DEFAULT 0,
    denied_calls int NOT NULL DEFAULT 0);
CREATE TABLE credentials (
    token_hash text PRIMARY KEY, trial_id text NOT NULL REFERENCES trials,
    attempt_no int NOT NULL, expires_at timestamptz NOT NULL, revoked boolean NOT NULL DEFAULT false);
CREATE TABLE proxy_calls (
    call_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), trial_id text NOT NULL REFERENCES trials,
    attempt_no int NOT NULL,
    status text NOT NULL CHECK (status IN ('reserved', 'settled', 'released', 'denied',
        'charged_unsettled')),
    reserved_micro bigint NOT NULL DEFAULT 0, reserved_tokens bigint NOT NULL DEFAULT 0,
    actual_micro bigint NOT NULL DEFAULT 0, tokens_in bigint NOT NULL DEFAULT 0,
    tokens_out bigint NOT NULL DEFAULT 0, model text NOT NULL DEFAULT '',
    request_hash text NOT NULL DEFAULT '', detail text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE events (
    event_id bigserial PRIMARY KEY, run_id text NOT NULL, trial_id text,
    kind text NOT NULL, payload jsonb NOT NULL DEFAULT '{}', created_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX events_run ON events (run_id, event_id);

CREATE FUNCTION pg_forbid() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION '% on % is not allowed (immutable evidence)', TG_OP, TG_TABLE_NAME; END $$;
CREATE TRIGGER suites_immutable BEFORE UPDATE OR DELETE ON suites FOR EACH ROW EXECUTE FUNCTION pg_forbid();
CREATE TRIGGER suite_tasks_immutable BEFORE UPDATE OR DELETE ON suite_tasks FOR EACH ROW EXECUTE FUNCTION pg_forbid();
CREATE TRIGGER agents_immutable BEFORE UPDATE OR DELETE ON agents FOR EACH ROW EXECUTE FUNCTION pg_forbid();
CREATE TRIGGER results_immutable BEFORE UPDATE OR DELETE ON results FOR EACH ROW EXECUTE FUNCTION pg_forbid();
CREATE TRIGGER artifacts_immutable BEFORE UPDATE OR DELETE ON artifacts FOR EACH ROW EXECUTE FUNCTION pg_forbid();
CREATE TRIGGER events_immutable BEFORE UPDATE OR DELETE ON events FOR EACH ROW EXECUTE FUNCTION pg_forbid();
CREATE TRIGGER trials_nodelete BEFORE DELETE ON trials FOR EACH ROW EXECUTE FUNCTION pg_forbid();
CREATE TRIGGER runs_nodelete BEFORE DELETE ON runs FOR EACH ROW EXECUTE FUNCTION pg_forbid();

CREATE FUNCTION pg_run_definition_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF (NEW.run_id, NEW.request_id, NEW.request_hash, NEW.label, NEW.cache_identity, NEW.definition_hash, NEW.agent_id, NEW.suite_id, NEW.suite_version,
      NEW.spec, NEW.concurrency, NEW.timeout_s, NEW.max_attempts, NEW.run_cost_cap_micro)
     IS DISTINCT FROM (OLD.run_id, OLD.request_id, OLD.request_hash, OLD.label, OLD.cache_identity, OLD.definition_hash, OLD.agent_id, OLD.suite_id,
      OLD.suite_version, OLD.spec, OLD.concurrency, OLD.timeout_s, OLD.max_attempts, OLD.run_cost_cap_micro)
  THEN RAISE EXCEPTION 'run definition is immutable'; END IF;
  RETURN NEW; END $$;
CREATE TRIGGER runs_definition BEFORE UPDATE ON runs FOR EACH ROW EXECUTE FUNCTION pg_run_definition_immutable();

-- A terminal trial status can never change; terminal states also need a result row.
CREATE FUNCTION pg_trial_terminal_once() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF OLD.status NOT IN ('queued', 'running') AND NEW.status IS DISTINCT FROM OLD.status THEN
    RAISE EXCEPTION 'trial % already has a terminal outcome', OLD.trial_id; END IF;
  IF (NEW.trial_id, NEW.identity, NEW.run_id, NEW.task_id, NEW.task_hash, NEW.seed)
     IS DISTINCT FROM (OLD.trial_id, OLD.identity, OLD.run_id, OLD.task_id, OLD.task_hash, OLD.seed)
  THEN RAISE EXCEPTION 'trial definition is immutable'; END IF;
  RETURN NEW; END $$;
CREATE TRIGGER trials_terminal BEFORE UPDATE ON trials FOR EACH ROW EXECUTE FUNCTION pg_trial_terminal_once();
