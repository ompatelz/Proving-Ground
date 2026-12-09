# Dashboard read contract (v1)

The dashboard only reads. It calls the documented `GET /v1/...` resources below, expects every
body to carry `"schema_version": 1`, and shows a clear error for any other version. It computes
no statistics: intervals, p-values, MDE and verdicts come from the analysis service. The only
derived value is per-task consistency (a count of solved seeds). Offline sample data in
`fixtures/v1/` follows this shape and sets `"synthetic": true`; the page then shows a banner.

| Path | Body (fields the page uses) |
|---|---|
| `GET /v1/runs` | `runs[]`: Run |
| `GET /v1/runs/{id}` | Run |
| `GET /v1/runs/{id}/trials` | `trials[]`: `trial_id, task_id, seed, status (scored\|running\|infra_failed), resolved, cost_usd, wall_s, failure_tags[], attempts, scorer_flaky?` |
| `GET /v1/trials/{id}` | `trial_id, run_id, task_id, seed, status, resolved, attempts[{n,status,detail}], scorer{version,command,detail,cases[{name,outcome}]}, trajectory[{step,kind,tool,summary,content,cost_usd,cumulative_cost_usd,tokens_in,tokens_out,redactions}], failure_tags[{tag,source(human\|heuristic\|judge),classifier_version,calibrated}], patch{files[{path,added,removed}],diff}, artifacts[{artifact_id,kind,size_bytes}]` |
| `GET /v1/comparisons` | `comparisons[{comparison_id,base_run_id,candidate_run_id,created_at,verdict}]` (**not in the requirements table; needed to list comparisons**) |
| `GET /v1/comparisons/{id}` | `base, candidate` (Run), `matched_set_hash, n_pairs, table{both,only_base,only_candidate,neither}, method{name,version}, p_value, estimate{diff,low,high,level}, mde{value,alpha,power,baseline_rate,n,assumptions}, cost{delta_per_resolved_usd}, flip_rule, flips[{task_id,direction(fixed\|broken),base_solved,candidate_solved,seeds,base_trial_id,candidate_trial_id}], excluded[{task_id,reason}], gate{verdict(pass\|fail\|inconclusive),policy_id,policy_version,thresholds,reasons[]}` |

**Run:** `run_id, label, status (queued\|running\|completed\|failed\|cancelled), created_at, agent{name,version,model,git_sha}, suite{suite_id,version,hash,task_count,provenance?{source,acquired_on,terms_review,exclusion_rationale}}, seeds[], analysis_version, progress{queued,running,completed,failed,total}, summary{n_trials,resolved,rate,rate_low,rate_high,cost_per_trial_usd,cost_per_resolved_usd,infra_failures,agent_failures,retries}`.
Fractions are 0..1; `rate*` and `estimate` are fractions, not percents; money is USD.

## Safety rules the page enforces
- All server text is inserted as text, never as markup; links built from data stay inside the page.
- Only the listed trajectory fields are rendered, so extra fields such as reasoning are ignored. Known secret formats are masked again in the browser as a second line of defence; the server must still redact before storage.
- No artifact is fetched or linked; only artifact IDs are shown. Downloads belong to an authorized API.
- Authentication: the page sends no credentials of its own. Serve it behind the same origin/proxy as the API (cookie or proxy-injected token). `api_base` comes from `config.json`, never from the URL.
- Live status: bounded polling (`poll_seconds`, `poll_max` in `config.json`) of the run and its trials while a run is queued or running. `GET /v1/runs/{id}/events` is not used yet.

## Backend gaps to settle with the platform owner
1. `GET /v1/comparisons` (list) and `GET /v1/runs` (list) with the summary fields above.
2. Per-trial `scorer_flaky` and a suite-level flake rate are not in the requirements; flaky views use seed consistency only.
3. Failure-label calibration (agreement with human labels) must come from the service; the page shows labels as unchecked unless `calibrated` is true and shows no agreement figure.

## Real backend additions handled (verified live)
- `status` values `scored|running|queued|infra_failed|cancelled` plus `outcome` (precise platform status).
- Comparison: `mde` may be `{status:"unavailable", reason, value:null}` (shown as unavailable, never as a number); `p_value` may be null (omitted);
  `design_support{supported,reasons}` with `supported:false` shows a low-support warning; `estimate.level` is the confidence level used.
- Run `synthetic:true` shows a harness-data banner; `suite.provenance` is shown on the run page.
- Artifacts are listed by kind only; downloads are `GET /v1/trials/{id}/artifacts/{kind}` with a token and are not linked from the page.
