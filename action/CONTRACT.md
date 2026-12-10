# Action integration contract (v1)

## Spec file (`spec` input)
JSON, see `fixtures/spec.json` (placeholder hashes). Every field feeds the cache identity.

| Field | Rule |
|---|---|
| `suite{suite_id,version,hash}` | hash is 64 hex |
| `task_hashes[]` | unique 64-hex task digests (order ignored) |
| `seeds[]` | unique non-negative integers (order ignored) |
| `budgets{}` | finite positive numbers (NaN and infinity rejected) (per-trial/run cost, timeouts, tokens) |
| `scorer_version`, `analysis_version` | non-empty strings |
| `image_digests[]` | pinned `...@sha256:<64 hex>`; tags are rejected |
| `agents.base`, `agents.candidate` | `{name, git_sha (40 hex), config{}, image_digest (sha256)}` |

`identity = sha256(canonical JSON of all of the above for one side)`, `identity_version` 1. Any change, including a
different candidate commit, gives a different key. Mutable references (branch names, image tags) are refused,
so a stale result cannot be reused under a moved tag.

## Service calls (all `schema_version: 1`, `Authorization: Bearer <api-token>`)
1. `POST /v1/runs` for base then candidate with
   `{client_request_id, cache_identity, reuse_completed, agent, suite, task_hashes, seeds, budgets, scorer_version, analysis_version}`
   -> `{run_id, status}`. `client_request_id` is idempotent: the same ID with the same body returns the same run.
   Two different things are sent and must not be confused:
   - `cache_identity` is the **content** identity (above). Base only: `client_request_id = cache_identity` and `reuse_completed = true`,
     so any workflow reuses a finished base run with the same content. Runs with infrastructure-failed trials must not be reused.
   - Candidate: `reuse_completed = false` and `client_request_id = sha256(["candidate-run", cache_identity, invocation_id])`.
     The backend must never satisfy a candidate by content; it only returns an existing run for an identical `client_request_id`.
     So two evaluations of an identical spec start two runs, while a retry of the same invocation returns the same run.
   - `invocation_id` = `<repo>/<run_id>/<run_attempt>/<job>` on GitHub (a re-run attempt is a new invocation), else random per process.
     It is echoed in the verdict file as `invocation_id`.
2. `GET /v1/runs/{run_id}` until `status` is `completed`. `failed`/`cancelled` or a timeout means no verdict (exit 3).
3. `POST /v1/comparisons {client_request_id, base_run_id, candidate_run_id}` -> `{comparison_id}`. `client_request_id = sha256(["comparison", base_run_id, candidate_run_id, base_identity, candidate_identity])`, so it changes whenever either selected run changes; the backend must not return an older comparison for a different run pair.
4. `POST /v1/gates/check {comparison_id, policy_id}` -> verdict body below. The action adds `comparison_id`, `base_run_id`, `candidate_run_id` if missing.

## Verdict body
`{schema_version:1, verdict: pass|fail|inconclusive, reasons[], policy{id,version,thresholds}, estimate{diff,low,high,level}, n_pairs, mde{value,assumptions}, cost{delta_per_resolved_usd}, flips[{task_id,direction}], comparison_id, synthetic?}`.
Unknown verdicts or a missing estimate are errors, never a pass. `synthetic: true` bodies are refused unless `--allow-synthetic`; the composite exposes that only for the job summary as `allow-synthetic-summary` (default false), and `post` never accepts it.

## Exit codes
`pass` 0, `fail` 1, `inconclusive` 2 (0 with `inconclusive: neutral`), error 3. Fork pull requests are skipped with a notice (verdict `skipped`).

## Not yet verified
The `/v1/runs`, `/v1/comparisons` and `/v1/gates/check` request shapes above are this slice's proposal; the platform worker's
actual shapes must be matched. Tested only against a local test double.
