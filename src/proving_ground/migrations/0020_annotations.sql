-- F19: append-only per-trial failure labels with explicit provenance (see docs/ANNOTATIONS.md).
-- 'human' provenance is self-asserted by the holder of the write token; the database cannot verify it.
CREATE TABLE annotation_labelsets (
    labelset_id text PRIMARY KEY,
    source text NOT NULL CHECK (source IN ('human', 'heuristic', 'judge')),
    labeler text NOT NULL CHECK (labeler ~ '^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,63}$'),
    version text NOT NULL CHECK (version ~ '^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,63}$'),
    taxonomy_version text NOT NULL CHECK (taxonomy_version ~ '^[0-9a-f]{16}$'),
    synthetic boolean NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, labeler, version, taxonomy_version, synthetic));
CREATE TABLE annotation_requests (
    request_id text PRIMARY KEY CHECK (request_id ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'),
    request_hash text NOT NULL,
    labelset_id text NOT NULL REFERENCES annotation_labelsets,
    created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE annotations (
    annotation_id text PRIMARY KEY,
    request_id text NOT NULL REFERENCES annotation_requests,
    labelset_id text NOT NULL REFERENCES annotation_labelsets,
    trial_id text NOT NULL REFERENCES trials,
    label text NOT NULL CHECK (label ~ '^[a-z_]{1,48}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (labelset_id, trial_id));
CREATE INDEX annotations_trial ON annotations (trial_id, labelset_id);
CREATE INDEX annotations_request ON annotations (request_id);
CREATE TABLE annotation_calibrations (
    calibration_id text PRIMARY KEY,
    reference_labelset_id text NOT NULL REFERENCES annotation_labelsets,
    candidate_labelset_id text NOT NULL REFERENCES annotation_labelsets,
    matched_trials_hash text NOT NULL,
    n_matched int NOT NULL CHECK (n_matched >= 0),
    min_labels int NOT NULL CHECK (min_labels >= 50),
    agreement_claim_allowed boolean NOT NULL,
    report jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (reference_labelset_id <> candidate_labelset_id));
CREATE TRIGGER annotation_labelsets_immutable BEFORE UPDATE OR DELETE ON annotation_labelsets FOR EACH ROW EXECUTE FUNCTION pg_forbid();
CREATE TRIGGER annotation_requests_immutable BEFORE UPDATE OR DELETE ON annotation_requests FOR EACH ROW EXECUTE FUNCTION pg_forbid();
CREATE TRIGGER annotations_immutable BEFORE UPDATE OR DELETE ON annotations FOR EACH ROW EXECUTE FUNCTION pg_forbid();
CREATE TRIGGER annotation_calibrations_immutable BEFORE UPDATE OR DELETE ON annotation_calibrations FOR EACH ROW EXECUTE FUNCTION pg_forbid();
