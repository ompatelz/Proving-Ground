-- Bounded artifact lifecycle (F13): byte quotas enforced in the database, deterministic payload
-- pruning that keeps every hash/size reference, and an append-only audit trail.
-- Artifact payloads stay in PostgreSQL bytea (bounded v1 decision, see docs/ARTIFACTS.md).

-- The old blanket immutability trigger blocks the backfill below; it is replaced further down.
DROP TRIGGER artifacts_immutable ON artifacts;

ALTER TABLE artifacts ALTER COLUMN content DROP NOT NULL;
ALTER TABLE artifacts
    ADD COLUMN state text NOT NULL DEFAULT 'stored'
        CHECK (state IN ('stored', 'pruned', 'quota_dropped')),
    ADD COLUMN created_at timestamptz,
    ADD COLUMN run_id text;
UPDATE artifacts a SET run_id = t.run_id FROM trials t WHERE t.trial_id = a.trial_id;
UPDATE artifacts a SET created_at = coalesce(
    (SELECT r.created_at FROM results r WHERE r.trial_id = a.trial_id), now());
ALTER TABLE artifacts ALTER COLUMN created_at SET NOT NULL, ALTER COLUMN created_at SET DEFAULT now(),
    ALTER COLUMN run_id SET NOT NULL;
ALTER TABLE artifacts ADD CONSTRAINT artifacts_state_content
    CHECK ((state = 'stored') = (content IS NOT NULL));
-- Retention scans are bounded index range scans, never table scans.
CREATE INDEX artifacts_prunable ON artifacts (kind, created_at, trial_id, attempt_no) WHERE state = 'stored';
CREATE INDEX artifacts_prunable_run ON artifacts (run_id, kind, created_at, trial_id, attempt_no) WHERE state = 'stored';

CREATE TABLE artifact_quota_policy (
    policy_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    max_artifact_bytes bigint NOT NULL CHECK (max_artifact_bytes BETWEEN 1 AND 16777216),
    max_trial_bytes bigint NOT NULL,
    max_run_bytes bigint NOT NULL,
    max_total_bytes bigint NOT NULL CHECK (max_total_bytes <= 1099511627776),
    actor text NOT NULL CHECK (actor ~ '^[A-Za-z0-9._:@-]{1,64}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (max_artifact_bytes <= max_trial_bytes AND max_trial_bytes <= max_run_bytes
           AND max_run_bytes <= max_total_bytes));
INSERT INTO artifact_quota_policy (max_artifact_bytes, max_trial_bytes, max_run_bytes, max_total_bytes, actor)
VALUES (1000000, 8000000, 2000000000, 50000000000, 'migration');
CREATE TRIGGER artifact_quota_policy_immutable BEFORE UPDATE OR DELETE ON artifact_quota_policy
    FOR EACH ROW EXECUTE FUNCTION pg_forbid();

CREATE TABLE artifact_usage (
    scope text NOT NULL CHECK (scope IN ('trial', 'run', 'total')),
    key text NOT NULL,
    bytes bigint NOT NULL DEFAULT 0 CHECK (bytes >= 0),
    artifacts bigint NOT NULL DEFAULT 0 CHECK (artifacts >= 0),
    PRIMARY KEY (scope, key));
INSERT INTO artifact_usage SELECT 'trial', trial_id, sum(size), count(*) FROM artifacts GROUP BY trial_id;
INSERT INTO artifact_usage SELECT 'run', run_id, sum(size), count(*) FROM artifacts GROUP BY run_id;
INSERT INTO artifact_usage SELECT 'total', 'all', coalesce(sum(size), 0), count(*) FROM artifacts;

CREATE TABLE artifact_prunes (
    prune_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor text NOT NULL CHECK (actor ~ '^[A-Za-z0-9._:@-]{1,64}$'),
    reason text NOT NULL CHECK (length(reason) BETWEEN 1 AND 200),
    policy jsonb NOT NULL,
    plan_digest text NOT NULL,
    artifacts_pruned int NOT NULL CHECK (artifacts_pruned > 0),
    bytes_freed bigint NOT NULL CHECK (bytes_freed >= 0),
    created_at timestamptz NOT NULL DEFAULT now());
CREATE TRIGGER artifact_prunes_immutable BEFORE UPDATE OR DELETE ON artifact_prunes
    FOR EACH ROW EXECUTE FUNCTION pg_forbid();

CREATE TABLE artifact_tombstones (
    trial_id text NOT NULL REFERENCES trials,
    attempt_no int NOT NULL,
    kind text NOT NULL,
    state text NOT NULL CHECK (state IN ('pruned', 'quota_dropped')),
    reason text NOT NULL CHECK (length(reason) BETWEEN 1 AND 200),
    sha256 text NOT NULL,
    size int NOT NULL,
    prune_id bigint REFERENCES artifact_prunes,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (trial_id, attempt_no, kind));
CREATE TRIGGER artifact_tombstones_immutable BEFORE UPDATE OR DELETE ON artifact_tombstones
    FOR EACH ROW EXECUTE FUNCTION pg_forbid();

-- Admission: integrity check, then quotas for EVERY kind. Lock order is trial -> run -> total (the
-- same order the Python prune uses), so concurrent completions and prunes cannot deadlock. An
-- over-quota artifact never fails the trial's completion: it is stored metadata-only ('quota_dropped')
-- with its true sha256/size, a tombstone and an 'artifact_quota_dropped' run event, so the loss is
-- explicit. 'patch' and 'score' are essential evidence: they are held to exactly the same hard limits
-- (nothing is exempt, so total bytes can never exceed max_total_bytes), but every other kind may only
-- fill 7/8 of the trial, run and total limits, leaving 1/8 headroom that only essential kinds can use.
CREATE FUNCTION pg_artifact_admit() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE q artifact_quota_policy; rid text; tb bigint; rb bigint; gb bigint; why text;
  ess boolean := NEW.kind IN ('patch', 'score');
BEGIN
  IF NEW.content IS NULL OR NEW.state <> 'stored' THEN
    RAISE EXCEPTION 'artifacts are inserted with content; metadata-only rows are created by policy';
  END IF;
  IF NEW.size <> octet_length(NEW.content) OR NEW.sha256 <> encode(sha256(NEW.content), 'hex') THEN
    RAISE EXCEPTION 'artifact size/sha256 do not match its content';
  END IF;
  SELECT run_id INTO rid FROM trials WHERE trial_id = NEW.trial_id;
  IF rid IS NULL THEN RAISE EXCEPTION 'artifact for unknown trial %', NEW.trial_id; END IF;
  NEW.run_id := rid;
  NEW.created_at := now();
  SELECT * INTO q FROM artifact_quota_policy ORDER BY policy_id DESC LIMIT 1;
  INSERT INTO artifact_usage (scope, key) VALUES ('trial', NEW.trial_id), ('run', rid), ('total', 'all')
      ON CONFLICT DO NOTHING;
  SELECT bytes INTO tb FROM artifact_usage WHERE scope = 'trial' AND key = NEW.trial_id FOR UPDATE;
  SELECT bytes INTO rb FROM artifact_usage WHERE scope = 'run' AND key = rid FOR UPDATE;
  SELECT bytes INTO gb FROM artifact_usage WHERE scope = 'total' AND key = 'all' FOR UPDATE;
  IF NEW.size > q.max_artifact_bytes THEN why := 'artifact_bytes';
  ELSIF tb + NEW.size > q.max_trial_bytes - (CASE WHEN ess THEN 0 ELSE q.max_trial_bytes / 8 END) THEN why := 'trial_bytes';
  ELSIF rb + NEW.size > q.max_run_bytes - (CASE WHEN ess THEN 0 ELSE q.max_run_bytes / 8 END) THEN why := 'run_bytes';
  ELSIF gb + NEW.size > q.max_total_bytes - (CASE WHEN ess THEN 0 ELSE q.max_total_bytes / 8 END) THEN why := 'total_bytes';
  END IF;
  IF why IS NOT NULL THEN
    INSERT INTO artifact_tombstones (trial_id, attempt_no, kind, state, reason, sha256, size)
        VALUES (NEW.trial_id, NEW.attempt_no, NEW.kind, 'quota_dropped', 'quota:' || why, NEW.sha256, NEW.size);
    INSERT INTO events (run_id, trial_id, kind, payload) VALUES (rid, NEW.trial_id, 'artifact_quota_dropped',
        jsonb_build_object('kind', NEW.kind, 'attempt_no', NEW.attempt_no, 'size', NEW.size,
                           'sha256', NEW.sha256, 'reason', why, 'essential', ess));
    NEW.content := NULL;
    NEW.state := 'quota_dropped';
  ELSE
    UPDATE artifact_usage SET bytes = bytes + NEW.size, artifacts = artifacts + 1
     WHERE (scope = 'trial' AND key = NEW.trial_id) OR (scope = 'run' AND key = rid)
        OR (scope = 'total' AND key = 'all');
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER artifacts_admit BEFORE INSERT ON artifacts FOR EACH ROW EXECUTE FUNCTION pg_artifact_admit();

-- Rows are never deleted. The only permitted update is the prune transition (stored -> pruned,
-- payload removed, every identifying column unchanged), and only inside artifact_lifecycle.execute_prune
-- (which sets a transaction-local flag). The flag is defence in depth against accidents and bugs,
-- not an access-control boundary: restrict database roles for that.
CREATE FUNCTION pg_artifact_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'DELETE on artifacts is not allowed (immutable evidence)';
  END IF;
  IF current_setting('pg.artifact_lifecycle', true) IS DISTINCT FROM 'prune'
     OR OLD.state <> 'stored' OR NEW.state <> 'pruned' OR NEW.content IS NOT NULL
     OR (NEW.trial_id, NEW.attempt_no, NEW.kind, NEW.sha256, NEW.size, NEW.created_at, NEW.run_id)
        IS DISTINCT FROM (OLD.trial_id, OLD.attempt_no, OLD.kind, OLD.sha256, OLD.size, OLD.created_at, OLD.run_id)
  THEN
    RAISE EXCEPTION 'UPDATE on artifacts is not allowed (immutable evidence)';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER artifacts_guard BEFORE UPDATE OR DELETE ON artifacts FOR EACH ROW EXECUTE FUNCTION pg_artifact_guard();
