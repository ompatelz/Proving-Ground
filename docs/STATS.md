# Statistics, comparison policy and failure analysis (`pg-analysis/1`)

Package: `proving_ground.analysis` (stdlib only, no new dependencies, no DB/CLI coupling). Every
function takes and returns JSON-serialisable data. Status: **implemented and unit/simulation
tested; no observed agent data exists yet.** Simulation results below are labelled as such and
say nothing about any real agent.

## Public API

| Function | Purpose |
|---|---|
| `compare(base_rows, candidate_rows, *, confidence, bootstrap_resamples=10000, bootstrap_seed=0, infra_policy="exclude", unmatched="error", flaky_tasks=(), flaky_policy="include")` | Validate, pair and compare -> `pg-comparison/1` dict |
| `pair_rows(...)` / `compare_paired(paired, ...)` | The two halves of `compare` |
| `GatePolicy(...)`, `evaluate_gate(comparison, policy, mde=None)`, `check_gate(base, cand, policy, **compare_kwargs)` | Versioned gate -> `pg-gate/1` dict (`check_gate` returns `{"comparison", "gate"}`) |
| `simulate_gate(policy, n_tasks, p_base, effect, discordance, n_sims, seed)` | Verdict frequencies under an assumed truth (simulation) |
| `exact_power`, `simulate_power`, `mde(..., method="exact"\|"simulation")` | Power / MDE for the paired single-seed design |
| `consistency_summary(rows)` | Flake and consistency summary -> `pg-consistency/1` |
| `tag_trajectory(traj)`, `calibrate(judge_version, judge_labels, human_labels)`, `FailureJudge` protocol | Heuristic tags; judge calibration vs human labels |
| `wilson`, `mcnemar_exact`, `newcombe_paired`, `cohens_kappa` | Primitives |

Errors: `AnalysisInputError(ValueError)` with `.issues` (all problems, not just the first).
`python -m proving_ground.analysis.validation` regenerates the simulation evidence (~2 min).

## Input: result row `pg-result-row/1`

```json
{"task_hash": "sha256...", "seed": 0, "status": "completed", "resolved": true,
 "cost_usd": 0.12, "environment": "image digest / env id", "budgets": {"usd": 1.0, "tokens": 200000},
 "trial_id": "optional, echoed into per-task links"}
```
Extra keys are ignored. `environment` and `budgets` are required so comparability is checkable.

* `completed` needs boolean `resolved`. `agent_timeout`, `agent_budget_exceeded`, `agent_error`
  are **unresolved agent outcomes** (`resolved` must be false/null). `infra_error`,
  `scorer_error`, `cancelled`, `pending` (and store aliases `infra_failed`, `scored`) carry no
  agent outcome. Policy choice: timeouts/budget overruns count against the agent.
* Pairing key `(task_hash, seed)`. Always an error: duplicate keys, differing
  `environment`/`budgets` for a key. Missing keys: error unless `unmatched="exclude"`.
  Infra-type rows: pair excluded and listed (`infra_policy="exclude"`) or error. Excluded pairs
  never count as agent failures; their fraction is reported and gated.
* `flaky_tasks` (from `consistency_summary`) are included by default; `flaky_policy="exclude"`
  drops them with reason `flaky_excluded`. Down-weighting is **not implemented**.
* `matched_set_hash` fingerprints all keys with environment/budgets (order independent).

## Output: comparison `pg-comparison/1`

Keys: `analysis_version`, `kind` (`"observed"`), `confidence`, `matched_set_hash`, `design`
(`n_tasks`, `n_pairs`, `single_seed_per_task`, `seeds_per_task`), `exclusions`
(`n_expected_pairs`, `n_excluded`, `excluded_fraction`, `items`), `base`/`candidate`
(`n_pairs`, `resolved`, `pass_rate`, `wilson_ci`), `paired_table`
(`both`/`base_only`/`candidate_only`/`neither`), `estimate` (`method`, `difference` =
candidate - base, `ci`, `p_value_two_sided`, `confidence`, `bootstrap_ci_secondary`), `bootstrap`
(`resamples`, `seed`, `unit`), `cost` (`complete`, `n_pairs_with_cost`, `n_pairs_cost_missing`,
`undefined_reasons`, `metrics.{cost_per_trial_base|candidate|diff, cost_per_resolved_base|candidate|ratio}`
each `{estimate, ci, undefined_resample_fraction}`), `flips` counts and `tasks` (per task:
`n_pairs`, `base_resolved`, `candidate_resolved`, `change` in improved/regressed/unchanged,
`base_trial_ids`, `candidate_trial_ids` for UI links).

## Methods

1. **Single-run pass rate:** Wilson score interval (Wilson 1927). Assumes independent trials, so
   with repeated seeds per task it is anti-conservative (flagged in `wilson_note`).
2. **Paired binary, one seed per task:** exact McNemar test (McNemar 1947) - two-sided
   conditional binomial on discordant pairs; plus Newcombe's (1998) method-10 interval for the
   paired difference (Wilson-based MOVER with a phi correction). p-value and interval are
   separate procedures and can disagree at the edges.
3. **Repeated seeds:** McNemar is not valid (trials within a task are dependent), so the primary
   estimate is the mean over tasks of (candidate pass fraction - base pass fraction) with a
   **percentile cluster bootstrap resampling tasks** (Efron 1979; clustered errors per Miller 2024).
   Tasks are weighted equally. Percentile intervals are crude for small task counts (see
   validation). No p-value is reported for this path.
4. **Cost:** cost per trial = mean cost over pairs where both arms have cost; cost per resolved =
   total cost / resolved count (failed trials' spend included). Intervals: task-cluster bootstrap,
   including paired difference of cost per trial and ratio candidate/base of cost per resolved.
   **Cost per resolved is `null` with reason `zero_successes` when an arm resolved nothing** -
   never infinity or zero; resamples with zero successes are dropped and their fraction is
   reported (`undefined_resample_fraction`). Missing costs are flagged (`complete: false`) and
   excluded from cost statistics only.
5. **Power / MDE (`power.py`):** design = one seed per task, exact McNemar. Inputs are
   `n_tasks`, `p_base`, `effect` **and `discordance`** (probability exactly one arm resolves a
   task). Baseline rate alone does not determine power; high correlation between arms (low
   discordance) shrinks the MDE. `discordance_from_correlation` converts an assumed phi.
   `exact_power` enumerates the trinomial of (base-only, candidate-only, rest); `simulate_power`
   is seeded Monte Carlo reporting `mc_se` and a Wilson interval. `mde` is the first grid effect
   with power >= target (sawtooth caveat in output). The discordance must be assumed or estimated
   from pilot data; it is not knowable from the suite size. MDE for repeated-seed (clustered)
   designs is **not implemented**.

## Gate policy `pg-gate-policy/1`

All thresholds are explicit constructor arguments with no universal defaults:
`quality_mode` (`noninferiority` | `superiority`), `quality_margin`, `confidence`, `min_pairs`
(tasks), `max_excluded_fraction`, optional `cost_ratio_max`,
`max_undefined_resample_fraction` (0.05). Policy digest = SHA-256 of canonical JSON.

* threshold = -margin (non-inferiority) or +margin (superiority) on candidate - base pass rate.
* Quality: whole CI above threshold -> pass; whole CI below -> fail; else inconclusive.
* Cost (if gated): CI of cost-per-resolved ratio <= max -> pass; lower bound > max -> fail;
  else inconclusive; undefined (zero successes), missing or unstable cost -> inconclusive.
* Guards: fewer tasks than `min_pairs` or too many exclusions force **inconclusive** (even if a
  criterion would fail - weak evidence cannot confirm a failure).
* Overall: any fail -> fail; all gated criteria pass -> pass; else inconclusive.
* `evaluate_gate` requires `comparison.confidence == policy.confidence`.

**Non-significance is not equivalence.** A non-significant McNemar test never yields "pass"; pass
requires the interval to exclude regressions worse than the declared margin. The two-sided
`confidence` interval makes each bound one-sided at `(1+confidence)/2` (0.90 -> 0.95).

### Cautions (not enforced by code)

* **Multiple comparisons:** each gate evaluation is a single decision. Evaluating many candidates,
  subgroups, metrics or policies and acting on any "pass"/"fail" inflates error rates; no
  correction (Bonferroni/Holm/FDR) is implemented. Predeclare the primary comparison.
* **Sequential peeking:** re-running the gate as trials accumulate, or adding seeds/tasks until a
  verdict appears, breaks the stated error rates; no alpha-spending is implemented. Fix tasks,
  seeds and the policy before the run.
* Generalisation is limited to the task suite; tasks are treated as exchangeable draws only as an
  assumption. Fixing the suite and fitting the policy to it overstates evidence.

## Flakes and consistency

`consistency_summary`: repeated rows for the same `(task, seed)` are repeated scoring -
disagreement = `scoring_flaky` (rate with Wilson interval). Disagreement across seeds of a task =
`seed_variable` (agent non-determinism). Per task: pass rate, `consistency = max(p, 1-p)`, label.
Deterministic and order independent.

## Failure analysis (`failures.py`)

`tag_trajectory` (`failure-heuristics/1`) applies deterministic rules to unresolved trials and
returns tags with evidence: `budget_exhausted`, `timeout`, `infinite_loop` (>=5 identical calls),
`edit_application_failure`, `environment_problem` (error-text patterns), `wrong_file_located` and
`correct_file_wrong_fix` (need `gold_files`), else `unclassified`. Tags are hypotheses. **`misread_test`
has no heuristic** (needs human review or a calibrated judge). The trajectory schema
`pg-trajectory/0` is provisional until the adapter trace format (F6) is fixed.
`FailureJudge` is an optional interface; `calibrate` reports agreement, Cohen's kappa with a
bootstrap interval and confusion counts against **human labels you supply**, and sets
`agreement_claim_allowed = false` below `min_labels` (default 50). No human labels exist in this
repo and none are fabricated; unit tests use tiny synthetic label lists only to test arithmetic.

## Validation evidence (SIMULATION only)

Seed 20261209; `python -m proving_ground.analysis.validation`; 4000 sims per McNemar/Newcombe
row, 400 sims x 400 bootstrap resamples per bootstrap row. MC SE = sqrt(p(1-p)/n_sims).

| Check | Result |
|---|---|
| Exact McNemar null rejection (alpha .05, p_base .5, discordance .3) | n=25: 0.0175 (exact 0.0178); n=50: 0.0278 (0.0275); n=100: 0.0260 (0.0307); MC SE ~0.002-0.003 -> conservative as expected |
| Power vs exact enumeration (n=50) | effect .1: 0.172 vs 0.179; .2: 0.695 vs 0.699; .3: 1.000 vs 0.999 (MC SE <= 0.007, within ~1 SE) |
| Newcombe 90% coverage | n=50, effect 0: 0.901; effect .1: 0.903 (SE 0.005); n=25, p_base .7, discordance .2: 0.938 (SE 0.004, conservative) |
| Cluster bootstrap 90% coverage, 40 tasks x 3 seeds | effect 0: 0.868 (SE 0.017); effect .1: 0.915 (SE 0.014) -> slight under-coverage at the null; interpret with this in mind |

Exact MDE (power .8, alpha .05, p_base .5, grid .005), by discordance .2/.3/.4:
n=25: none/0.30/0.35; n=50: 0.18/0.22/0.255; n=100: 0.13/0.16/0.185; n=200: 0.095/0.115/0.13.
So a 50-task single-seed suite cannot reliably resolve differences much under ~20 points unless
the arms are highly correlated - a property of the assumptions, not a claim about any agent.
Unit tests additionally check hand-worked fixtures (Wilson, McNemar, Newcombe, exact power,
cost per resolved, flips, kappa, flake counts) and simulation-vs-exact agreement within 4 MC SE
using 3000 sims.

## Not implemented / limitations

Multiple-comparison and sequential corrections; MDE and power for repeated-seed clustered
designs; flaky down-weighting; non-percentile (BCa/studentised) bootstraps; heuristic
`misread_test`; any calibrated judge (interface only); simulation of cost and exclusions in the
gate; persistence/API/CLI wiring (owned elsewhere). No observed benchmark claims are made.

## References

* Wilson, E.B. (1927). Probable inference, the law of succession, and statistical inference. *JASA* 22, 209-212.
* McNemar, Q. (1947). Note on the sampling error of the difference between correlated proportions. *Psychometrika* 12, 153-157.
* Newcombe, R.G. (1998). Improved confidence intervals for the difference between binomial proportions based on paired data. *Statistics in Medicine* 17, 2635-2650.
* Efron, B. (1979). Bootstrap methods: another look at the jackknife. *Annals of Statistics* 7, 1-26.
* Miller, E. (2024). Adding error bars to evals: a statistical approach to language model evaluations. [arXiv:2411.00640](https://arxiv.org/abs/2411.00640).
* Cohen, J. (1960). A coefficient of agreement for nominal scales. *Educational and Psychological Measurement* 20, 37-46.
