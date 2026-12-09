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
| `simulate_power_repeated_seed`, `mde_repeated_seed` | Simulated power / MDE for the repeated-seed (task-cluster) design |
| `mde_for_comparison(comparison, discordance=None, task_concentration=None, effect_sd=None)` | MDE block with explicit `status` (`available` / `unavailable` + reason); what backend/UI should call and render |
| `consistency_summary(rows)` | Flake and consistency summary -> `pg-consistency/1` |
| `tag_trajectory(traj)`, `calibrate(judge_version, judge_labels, human_labels)`, `FailureJudge` protocol | Heuristic tags; judge calibration vs human labels |
| `wilson`, `mcnemar_exact`, `newcombe_paired`, `cohens_kappa` | Primitives |

Errors: `AnalysisInputError(ValueError)` with `.issues` (all problems, not just the first).
`python -m proving_ground.analysis.validation [--full]` regenerates the simulation evidence (~4 min with `--full`).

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
(`n_tasks`, `n_pairs`, `single_seed_per_task`, `seeds_per_task`), `design_support`
(`supported`, `reasons`, `version`: whether the primary interval is inside its simulation-validated domain), `exclusions`
(`n_expected_pairs`, `n_excluded`, `excluded_fraction`, `items`), `base`/`candidate`
(`n_pairs`, `resolved`, `pass_rate`, `wilson_ci` - null for repeated seeds), `paired_table`
(`both`/`base_only`/`candidate_only`/`neither`), `estimate` (`method`, `difference` =
candidate - base, `ci`, `p_value_two_sided`, `confidence`, `interval_degenerate`, `bootstrap_ci_secondary`, `bootstrap_ci_degenerate`, `bootstrap_ci_role`), `bootstrap`
(`resamples`, `seed`, `unit`), `cost` (`complete`, `n_pairs_with_cost`, `n_pairs_cost_missing`,
`undefined_reasons`, `metrics.{cost_per_trial_base|candidate|diff, cost_per_resolved_base|candidate|ratio}`
each `{estimate, ci, undefined_resample_fraction}`), `flips` counts and `tasks` (per task:
`n_pairs`, `base_resolved`, `candidate_resolved`, `change` in improved/regressed/unchanged,
`base_trial_ids`, `candidate_trial_ids` for UI links).

## Methods

1. **Single-run pass rate:** Wilson score interval (Wilson 1927). Assumes independent trials, so
   with repeated seeds per task it is anti-conservative (flagged in `wilson_note`).
2. **Paired binary, one seed per task:** exact McNemar test (McNemar 1947) - two-sided
   conditional binomial on discordant pairs; plus Newcombe's (1998) **method 11** (continuity-corrected
   Wilson limits with a phi correction) for the paired difference. The uncorrected method 10 is in
   the code (`continuity=False`) but under-covered at boundary pass rates in simulation
   (0.875-0.879 at 20 tasks, nominal 0.90), so the corrected interval is the primary one.
3. **Repeated seeds (primary):** McNemar is not valid (trials within a task are dependent). The
   estimate is the mean over tasks of (candidate pass fraction - base pass fraction), tasks weighted
   equally, with a **Student-t interval over the per-task differences**, treating tasks as clusters
   (cluster-robust standard error as in Miller 2024). No p-value is reported. A **zero-variance guard**
   applies when every per-task difference is identical (a t interval would be a zero-width "certain"
   interval): the interval becomes a zero-event bound, allowing a fraction
   `theta = 1 - ((1-confidence)/2)^(1/n_tasks)` of unseen tasks to differ by the full [-1, 1] range
   (Clopper-Pearson zero-event limit), `interval_degenerate` is set, and the gate is inconclusive.
   **Percentile bootstrap is descriptive only**: with plain percentile limits coverage fell to
   0.81-0.87 at 10-20 tasks (it also under-covered at 40 tasks, 0.87-0.89). `bootstrap_ci_secondary`
   uses Hesterberg's (2015) small-sample expanded percentile levels; it is still not used by the gate.
4. **Cost:** cost per trial = mean cost over pairs where both arms have cost; cost per resolved =
   total cost / resolved count (failed trials' spend included). Intervals: task-cluster bootstrap with
   expanded percentile levels, including the paired difference of cost per trial and the ratio
   candidate/base of cost per resolved. **Cost per resolved is `null` with reason `zero_successes`
   when an arm resolved nothing** - never infinity or zero. Resamples with zero successes in an arm
   are dropped, which *conditions* the interval on having successes; the dropped fraction is reported
   (`undefined_resample_fraction`) and the interval is only gated inside the validated domain below.
   Missing costs are flagged (`complete: false`) and excluded from cost statistics only.
5. **Power / MDE (`power.py`):** design = one seed per task, exact McNemar. Inputs are
   `n_tasks`, `p_base`, `effect` **and `discordance`** (probability exactly one arm resolves a
   task). Baseline rate alone does not determine power; high correlation between arms (low
   discordance) shrinks the MDE. `discordance_from_correlation` converts an assumed phi.
   `exact_power` enumerates the trinomial of (base-only, candidate-only, rest); `simulate_power`
   is seeded Monte Carlo reporting `mc_se` and a Wilson interval. `mde` is the first grid effect
   with power >= target (sawtooth caveat in output). The discordance must be assumed or estimated
   from pilot data; it is not knowable from the suite size.
6. **Repeated-seed power / MDE (`simulate_power_repeated_seed`, `mde_repeated_seed`):** Monte Carlo
   under a stated model: base task pass probability `p_t ~ Beta(p_base*k, (1-p_base)*k)` with
   `task_concentration = k` (small k = near-deterministic, heterogeneous tasks), candidate
   `p'_t = clip(p_t + effect + N(0, effect_sd))`, `seeds` independent trials per task per arm;
   rejection = the task-cluster t interval excludes 0 and is not degenerate. `effect` is the
   pre-clipping shift. Both `task_concentration` and `effect_sd` must be assumed or estimated from
   pilot data. The MDE is the first grid crossing and carries Monte Carlo error. `mde_for_comparison`
   returns `status: "unavailable"` (with a reason) when assumptions are missing and **never
   substitutes a single-seed MDE for a repeated-seed design**.
## Gate policy `pg-gate-policy/1`

All thresholds are explicit constructor arguments with no universal defaults:
`quality_mode` (`noninferiority` | `superiority`), `quality_margin`, `confidence`, `min_pairs`
(tasks), `max_excluded_fraction`, optional `cost_ratio_max`,
`max_undefined_resample_fraction` (0.05). Policy digest = SHA-256 of canonical JSON.
Construction and `GatePolicy.from_dict` are strict: schema must equal `pg-gate-policy/1`; `name`
non-blank; numeric fields finite and non-bool (`min_pairs` an integer); `quality_margin` in [0,1),
`confidence` in (0,1), `max_excluded_fraction` and `max_undefined_resample_fraction` in [0,1],
`cost_ratio_max` positive; `from_dict` also rejects unknown or missing fields.

* threshold = -margin (non-inferiority) or +margin (superiority) on candidate - base pass rate.
* Quality: whole CI above threshold -> pass; whole CI below -> fail; else inconclusive.
* Cost (if gated): CI of cost-per-resolved ratio <= max -> pass; lower bound > max -> fail;
  else inconclusive; undefined (zero successes), missing or unstable cost -> inconclusive.
* Guards force **inconclusive** (even if a criterion would fail - weak evidence cannot confirm a
  failure): fewer tasks than `min_pairs`; too many exclusions; or `design_support.supported` is
  false, i.e. the design is outside the simulation-validated domain (`validity.py`): fewer than 10
  tasks (single seed) or 40 tasks (repeated seeds), fewer than 2 tasks, or zero-variance
  per-task differences. The cost criterion is additionally inconclusive unless
  `cost.validation.supported` (>= 40 tasks and >= 20 resolved trials per arm, complete cost data).
  **Confidence level:** all simulations were run at 90% two-sided, so `design_support` (and
  `cost.validation`) list `validated_confidence_levels: [0.9]` (`version: design-validity/2`);
  a gate at any other `confidence` is inconclusive with reason `unvalidated_confidence`.
  `compare` and the descriptive intervals remain available at any level. Supporting another level
  requires rerunning `validation` at it and extending `VALIDATED_CONFIDENCE_LEVELS`.
  These floors are where every tested scenario reached its validated coverage (below); they are
  not universal and should be revisited if the model of the task distribution changes.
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

Seed 20261209, all rows from `python -m proving_ground.analysis.validation --full`; nominal 90%
intervals; every coverage figure has Monte Carlo SE <= 0.006 (4000-5000 sims; 1000 for bootstrap
and cost rows, SE ~0.01). These are simulations of stated generative models, not observed agent
results, and do not cover all possible task distributions.

| Check | Result |
|---|---|
| Exact McNemar null rejection (alpha .05, p_base .5, discordance .3) | n=25: 0.0175 (exact 0.0178); n=50: 0.0278 (0.0275); n=100: 0.0260 (0.0307) - conservative as expected |
| McNemar power vs exact enumeration (n=50) | effect .1: 0.173 vs 0.179; .2: 0.695 vs 0.699; .3: 0.9995 vs 0.9993 (MC SE <= 0.007) |
| Newcombe method 10 (uncorrected), boundary, discordance .2 | 20 tasks p_base .1: 0.879; p_base .9: 0.875; 50 tasks p_base .1: 0.891 -> **under-covers**, not used |
| **Newcombe method 11 (primary, single seed)**, 30 feasible cells: n in {10,20,50} x p_base {.1,.5,.9} x discordance {.05,.2,.4} x effect {0,.1} | coverage 0.918-1.000 (all >= nominal; conservative) |
| **Task-cluster t interval (primary, repeated seeds)**, 3 seeds, scenarios interior / boundary (80% near-deterministic tasks) / bimodal Beta(.3,.3) / heterogeneous effects (sd .2) / mostly-zero (85% unsolvable), effects 0 and .1 | n>=40: 0.8895-0.916 (min: interior, effect .1, n=80); n=20: min 0.880 (mostly-zero, effect .1); n=10: min 0.854 (mostly-zero, effect .1) -> gate floor set at 40 tasks |
| Zero-variance guard, sparse true effect (3% of tasks differ by +0.6; truth 0.018) | 10 tasks: coverage 1.000 (73.7% of samples degenerate); 20: 0.9975 (54.7%); 40: 0.992 (29.6%) -> the guard never produced false certainty here |
| Descriptive quality bootstrap (interior/boundary/mostly-zero, 10-40 tasks, 300 resamples) | plain percentile min 0.814 (boundary, effect .1, n=10); expanded percentile min 0.874; both below the t interval -> descriptive only |
| Cost-per-resolved ratio (true ratio 1.25; Beta task heterogeneity; lognormal costs), expanded bootstrap | 0.883-0.901 when >= ~20 resolved trials and >= 40 tasks (plain percentile 0.872-0.887); 0.871-0.898 at <= 8 resolved (**below the gate's floor**); at 5% pass rate the point estimate was undefined in 24-56% of 1-seed samples |

The earlier 86.8% (400 sims, SE 0.017) was the plain percentile bootstrap at the null; the larger
runs confirm plain percentile under-coverage (about 0.87-0.89 at 20-40 tasks and lower at 10), which
is why it is no longer the primary or a gated interval.

Remaining known limitation: even the validated primary intervals reach about nominal minus ~1
percentage point in some cells (0.8895 vs 0.90 at the worst in the gated domain, ~2 MC SE). The cost-ratio
bootstrap is conditioned on resamples with successes, so it is only gated with >= 20 resolved
trials per arm and <= `max_undefined_resample_fraction` undefined resamples; it is approximate even
there (0.883-0.901 coverage).

Exact single-seed MDE (power .8, alpha .05, p_base .5, grid .005), by discordance .2/.3/.4:
n=25: none/0.30/0.35; n=50: 0.18/0.22/0.255; n=100: 0.13/0.16/0.185; n=200: 0.095/0.115/0.13.
Simulated repeated-seed MDE (3 seeds, p_base .5, effect_sd .1, 500 sims per grid point, step .02):
30 tasks: 0.22 (k=1) / 0.20 (k=4); 60 tasks: 0.14 / 0.14 (power at the crossing 0.80-0.84).
Both depend on the stated assumptions, not just baseline rate and size.

Unit tests check hand-worked fixtures (Wilson, McNemar, Newcombe, t quantiles, t interval, exact
power, cost per resolved, flips, kappa, flake counts), explicit all-equal / all-zero task
differences (never a zero-width interval; gate inconclusive), the validated-domain guards, the
MDE unavailable status, and simulation-vs-exact agreement within 4 MC SE.

## Not implemented / limitations

Multiple-comparison and sequential corrections; flaky down-weighting; BCa/studentised bootstraps; unbalanced-seed repeated-seed MDE (uses the minimum seed count); heuristic
`misread_test`; any calibrated judge (interface only); simulation of cost and exclusions in the
gate; persistence/API/CLI wiring (owned elsewhere). No observed benchmark claims are made.

## References

* Wilson, E.B. (1927). Probable inference, the law of succession, and statistical inference. *JASA* 22, 209-212.
* McNemar, Q. (1947). Note on the sampling error of the difference between correlated proportions. *Psychometrika* 12, 153-157.
* Newcombe, R.G. (1998). Improved confidence intervals for the difference between binomial proportions based on paired data. *Statistics in Medicine* 17, 2635-2650.
* Hesterberg, T. (2015). What teachers should know about the bootstrap: resampling in the undergraduate statistics curriculum. *The American Statistician* 69, 371-386.
* Efron, B. (1979). Bootstrap methods: another look at the jackknife. *Annals of Statistics* 7, 1-26.
* Miller, E. (2024). Adding error bars to evals: a statistical approach to language model evaluations. [arXiv:2411.00640](https://arxiv.org/abs/2411.00640).
* Cohen, J. (1960). A coefficient of agreement for nominal scales. *Educational and Psychological Measurement* 20, 37-46.
