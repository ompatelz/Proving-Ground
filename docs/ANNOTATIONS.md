# Failure annotations (F19)

Status: implemented and tested against real PostgreSQL (`tests/test_annotations.py`). **No real human
agreement exists in this repository.** Every label in the tests is a fabricated fixture that exercises
mechanics only; the project owner must supply reviewed human labels before any agreement number is quoted.

## Model

- **Labelset** = one labeler identity: `source` (`human` | `heuristic` | `judge`), `labeler` (reviewer id or
  classifier name), `version` (rubric / classifier version), `taxonomy_version` (hash of
  `analysis.failures.TAXONOMY`, currently enforced to be the current one) and an explicit `synthetic`
  boolean. `labelset_id` is the SHA-256 of that spec, so identical specs share one labelset.
- **Annotation** = one taxonomy label (`analysis.failures.TAXONOMY`) on one real trial (`trial_id` is the
  platform's actual result identity) inside a labelset. A labelset labels a trial at most once; there is no
  update or delete (database triggers refuse both). A changed opinion is a new labelset `version`.
  `annotation_id` is the SHA-256 of (labelset, trial, label).
- **Request** = a batch of 1-200 items with a client `request_id`. The whole body is fingerprinted: replay =
  idempotent 200 with the same ids; reusing the id with different content = 409; labelling a trial that is
  already labelled in the labelset = 409 ("duplicate" for the same label, "conflicting" otherwise); concurrent
  writers are serialized by unique constraints (exactly one wins, no 500).
- Only trials that **have a result and are not resolved** can be labelled (labels are failure labels).
- Every field is validated before the request is fingerprinted or stored (ids, labeler, version and trial ids
  are pattern-checked ASCII; containers, NaN, lone surrogates and absurd nesting are clean 4xx).
- **No free text** exists anywhere (labels, ids and versions are pattern-checked), so no hidden reasoning,
  prompts or secrets can be stored. Heuristic/judge *outputs* are just labels in their own labelset; they are
  never merged with, or substituted for, the trial's recorded result.

## Provenance limit (read this before quoting anything)

All writes use the single shared write token. A `human` labelset therefore only means "the token holder said
a human produced these"; the system cannot verify authorship, and every labelset and report carries
`provenance_verified: false`. Treat human agreement numbers as owner-attested, not independently audited.

## Calibration

`POST /v1/annotations/calibrations {reference_labelset_id, candidate_labelset_id, min_labels?}` matches the
two labelsets on the trials both labelled (at most 5000), runs `analysis.failures.calibrate` (confusion
counts, observed agreement with Wilson interval, Cohen's kappa, percentile-bootstrap interval; the bootstrap
is descriptive and can under-cover at small n) and stores an immutable report with the exact labelset ids and
descriptions, the matched-trials hash and the sample size. Same inputs give the same stored report (200).
(The `analysis.calibrate` module named in the task does not exist; the function lives in `analysis.failures`.)

`agreement_claim_allowed` is true only when the reference is a `human` labelset, neither labelset is
flagged `synthetic`, **no matched trial is synthetic according to its own immutable evidence**, and at least
`min_labels` trials matched. `min_labels` defaults to and cannot go below 50.
The synthetic-trial check does not trust the caller's flag: each matched trial is joined to its run's suite
(`suites.provenance.kind == 'synthetic'`), its result (`provenance.synthetic_or_observed == 'synthetic'`) and its
agent (`adapter == 'mock'`); any hit blocks the claim, and the counts plus an evidence hash are stored in
`report.trial_evidence` and in the calibration id. (Suite provenance is itself supplied at suite import, so this
is evidence-derived, not proof.) Otherwise `blockers` says why and the report must not be quoted as agreement. Zero overlap stores a report
without statistics.

## HTTP (wired with one call, `annotations_api.register`)

| Endpoint | Auth |
|---|---|
| `POST /v1/annotations` body `{request_id, labelset:{source,labeler,version,synthetic}, items:[{trial_id,label}]}` | write |
| `GET /v1/annotations?trial_id=&labelset_id=&limit=&offset=` (a filter is required, limit <= 200) | read |
| `GET /v1/annotations/labelsets`, `GET /v1/annotations/labelsets/{id}` | read |
| `POST /v1/annotations/calibrations` | write |
| `GET /v1/annotations/calibrations`, `GET /v1/annotations/calibrations/{id}` | read |

Errors: 422 invalid input, 409 conflict/duplicate, 404 unknown id, 401/403 auth. Migration `0020_annotations.sql`
adds four append-only tables; the worker, bindings and CLI are untouched.

## Not done

No automatic heuristic labelling of platform trials (the trajectory schema `pg-trajectory/0` is still
provisional), no reviewer identity verification, no multi-label trials, no UI.
