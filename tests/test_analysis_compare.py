import json
import math

import pytest
from analysis_helpers import arms, row

from proving_ground.analysis import compare

HAND = {"both": 5, "base_only": 1, "candidate_only": 3, "neither": 1}


def test_hand_worked_single_seed_comparison() -> None:
    base, cand = arms(HAND, base_cost=1.0, cand_cost=2.0)
    r = compare(base, cand, confidence=0.9, bootstrap_resamples=500)
    assert r["paired_table"] == {"both": 5, "base_only": 1, "candidate_only": 3, "neither": 1}
    assert r["estimate"]["method"] == "mcnemar_exact+newcombe_paired_cc"
    assert r["estimate"]["difference"] == pytest.approx(0.2)
    assert r["estimate"]["p_value_two_sided"] == pytest.approx(0.625)  # 2*(1+4)/16
    assert r["flips"] == {"improved": 3, "regressed": 1, "unchanged": 6}
    assert r["base"]["resolved"] == 6 and r["candidate"]["resolved"] == 8
    m = r["cost"]["metrics"]
    assert m["cost_per_trial_base"]["estimate"] == 1.0
    assert m["cost_per_trial_candidate"]["estimate"] == 2.0
    assert m["cost_per_resolved_base"]["estimate"] == pytest.approx(10 / 6)
    assert m["cost_per_resolved_candidate"]["estimate"] == pytest.approx(20 / 8)
    assert m["cost_per_resolved_ratio"]["estimate"] == pytest.approx(1.5)
    json.dumps(r)  # JSON-serialisable


def test_deterministic_given_seed() -> None:
    base, cand = arms(HAND)
    a = compare(base, cand, confidence=0.9, bootstrap_resamples=300, bootstrap_seed=7)
    assert a == compare(base, cand, confidence=0.9, bootstrap_resamples=300, bootstrap_seed=7)


def test_zero_successes_cost_per_resolved_undefined() -> None:
    base, cand = arms({"base_only": 3, "neither": 3})
    r = compare(base, cand, confidence=0.9, bootstrap_resamples=200)
    c = r["cost"]
    assert c["metrics"]["cost_per_resolved_candidate"]["estimate"] is None
    assert c["metrics"]["cost_per_resolved_candidate"]["ci"] is None
    assert c["metrics"]["cost_per_resolved_ratio"]["estimate"] is None
    assert c["undefined_reasons"] == {"candidate": "zero_successes"}


def test_missing_cost_flagged_and_excluded_from_cost_only() -> None:
    base, cand = arms(HAND)
    cand[0]["cost_usd"] = None
    r = compare(base, cand, confidence=0.9, bootstrap_resamples=200)
    assert r["cost"]["complete"] is False and r["cost"]["n_pairs_cost_missing"] == 1
    assert r["design"]["n_pairs"] == 10


def test_multi_seed_primary_is_task_cluster_t_interval() -> None:
    base = [row(f"t{i}", s, i < 2) for i in range(4) for s in range(3)]
    cand = [row(f"t{i}", s, True) for i in range(4) for s in range(3)]
    r = compare(base, cand, confidence=0.9, bootstrap_resamples=1000)
    e = r["estimate"]
    assert e["method"] == "task_cluster_t_interval" and e["p_value_two_sided"] is None
    assert e["difference"] == 0.5 and r["design"]["seeds_per_task"] == [3, 3]
    # hand-worked: task diffs [0,0,1,1]: mean .5, sd = sqrt(1/3); t_{.95,3} = 2.35336
    half = 2.353363 * math.sqrt(1 / 3) / 2
    assert e["ci"] == pytest.approx([0.5 - half, 0.5 + half], abs=1e-4)
    assert e["bootstrap_ci_role"] == "descriptive_only_not_validated_for_gating"
    assert r["base"]["wilson_ci"] is None  # Wilson is invalid for repeated seeds
    assert not r["design_support"]["supported"]  # 4 tasks is below the validated floor


@pytest.mark.parametrize("diff", [0, 1])
def test_all_equal_task_differences_never_give_false_certainty(diff: int) -> None:
    # 25 tasks x 3 seeds, every task has the identical difference (0 or +1)
    base = [row(f"t{i}", s, diff == 0) for i in range(25) for s in range(3)]
    cand = [row(f"t{i}", s, True) for i in range(25) for s in range(3)]
    r = compare(base, cand, confidence=0.9, bootstrap_resamples=200)
    e = r["estimate"]
    lo, hi = e["ci"]
    assert e["interval_degenerate"] and e["bootstrap_ci_degenerate"]
    assert e["bootstrap_ci_secondary"][0] == e["bootstrap_ci_secondary"][1]  # bootstrap is a point
    assert hi - lo > 0.1  # zero-event bound: 1 - 0.05**(1/25) = 0.113 of unseen tasks may differ
    assert lo < e["difference"] or e["difference"] == -1
    assert not r["design_support"]["supported"]
    assert any("degenerate_zero_variance" in x for x in r["design_support"]["reasons"])


def test_all_zero_single_seed_is_not_certain_either() -> None:
    base, cand = arms({"neither": 30})
    e = compare(base, cand, confidence=0.9, bootstrap_resamples=200)["estimate"]
    assert e["ci"][0] < -0.05 and e["ci"][1] > 0.05  # Newcombe CI stays wide at 0 vs 0 of 30


def test_single_task_has_no_interval_and_is_unsupported() -> None:
    base = [row("t", s, True) for s in range(3)]
    r = compare(base, base, confidence=0.9, bootstrap_resamples=200)
    assert r["estimate"]["ci"] is None and not r["design_support"]["supported"]


def test_flip_detail_links_trials() -> None:
    base = [row("t1", 0, False, trial_id="b1")]
    cand = [row("t1", 0, True, trial_id="c1")]
    t = compare(base, cand, confidence=0.9, bootstrap_resamples=100)["tasks"][0]
    assert t["change"] == "improved" and t["base_trial_ids"] == ["b1"]
    assert t["candidate_trial_ids"] == ["c1"]
