import json

import pytest
from analysis_helpers import arms, row

from proving_ground.analysis import compare

HAND = {"both": 5, "base_only": 1, "candidate_only": 3, "neither": 1}


def test_hand_worked_single_seed_comparison() -> None:
    base, cand = arms(HAND, base_cost=1.0, cand_cost=2.0)
    r = compare(base, cand, confidence=0.9, bootstrap_resamples=500)
    assert r["paired_table"] == {"both": 5, "base_only": 1, "candidate_only": 3, "neither": 1}
    assert r["estimate"]["method"] == "mcnemar_exact+newcombe_paired"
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


def test_multi_seed_uses_cluster_bootstrap() -> None:
    base = [row(f"t{i}", s, i < 2) for i in range(4) for s in range(3)]
    cand = [row(f"t{i}", s, True) for i in range(4) for s in range(3)]
    r = compare(base, cand, confidence=0.9, bootstrap_resamples=1000)
    assert r["estimate"]["method"] == "paired_cluster_bootstrap_percentile"
    assert r["estimate"]["p_value_two_sided"] is None
    assert r["estimate"]["difference"] == 0.5
    assert r["design"]["seeds_per_task"] == [3, 3]
    # hand-worked: per-task diffs [0,0,1,1]; mean of 4 resampled draws is in {0,.25,...,1}
    lo, hi = r["estimate"]["ci"]
    assert 0.0 <= lo <= 0.25 and 0.75 <= hi <= 1.0


def test_flip_detail_links_trials() -> None:
    base = [row("t1", 0, False, trial_id="b1")]
    cand = [row("t1", 0, True, trial_id="c1")]
    t = compare(base, cand, confidence=0.9, bootstrap_resamples=100)["tasks"][0]
    assert t["change"] == "improved" and t["base_trial_ids"] == ["b1"]
    assert t["candidate_trial_ids"] == ["c1"]
