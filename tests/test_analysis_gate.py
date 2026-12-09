import pytest
from analysis_helpers import arms

from proving_ground.analysis import GatePolicy, check_gate, evaluate_gate, simulate_gate
from proving_ground.analysis.compare import compare


def policy(**kw: object) -> GatePolicy:
    base: dict[str, object] = dict(
        name="test-only", quality_mode="noninferiority", quality_margin=0.10, confidence=0.9,
        min_pairs=10, max_excluded_fraction=0.1,
    )  # fmt: skip
    return GatePolicy(**{**base, **kw})  # type: ignore[arg-type]


def verdict(table: dict[str, int], **kw: object) -> str:
    b, c = arms(table, cand_cost=float(kw.pop("cand_cost", 1.0)))  # type: ignore[arg-type]
    out = check_gate(b, c, policy(**kw), bootstrap_resamples=300)
    assert out["gate"]["reasons"]
    return str(out["gate"]["verdict"])


def test_pass_fail_inconclusive_fixtures() -> None:
    assert verdict({"both": 40}) == "pass"  # CI [-0.088, 0.088] inside the -0.10 margin
    assert verdict({"base_only": 40}) == "fail"  # CI entirely below -0.10
    assert verdict({"both": 5, "base_only": 1, "candidate_only": 1, "neither": 3}) == "inconclusive"


def test_nonsignificance_is_not_pass() -> None:
    # exact McNemar p = 1.0 here, yet the gate must not call it a pass
    assert verdict({"both": 4, "base_only": 3, "candidate_only": 3, "neither": 0}) == "inconclusive"


def test_guards_force_inconclusive() -> None:
    assert verdict({"base_only": 8}) == "inconclusive"  # fewer than min_pairs=10 tasks
    b, c = arms({"both": 20})
    c[0] = {**c[0], "status": "infra_error", "resolved": None}
    g = check_gate(b, c, policy(max_excluded_fraction=0.01), bootstrap_resamples=200)["gate"]
    assert g["verdict"] == "inconclusive" and "too_many_exclusions" in g["reasons"][0]


def test_superiority_mode() -> None:
    assert (
        verdict({"candidate_only": 40}, quality_mode="superiority", quality_margin=0.05) == "pass"
    )
    assert verdict({"both": 40}, quality_mode="superiority", quality_margin=0.05) == "inconclusive"
    assert verdict({"base_only": 40}, quality_mode="superiority", quality_margin=0.05) == "fail"


def test_cost_rule() -> None:
    t = {"both": 40}
    assert verdict(t, cost_ratio_max=1.25, cand_cost=2.0) == "fail"  # ratio exactly 2.0
    assert verdict(t, cost_ratio_max=1.25, cand_cost=1.0) == "pass"
    assert verdict({"base_only": 20, "neither": 20}, cost_ratio_max=1.25) == "fail"  # quality
    # zero successes in candidate -> cost per resolved undefined -> inconclusive, not pass/inf
    z = {"base_only": 20}
    assert verdict(z, cost_ratio_max=1.25, quality_margin=0.9) == "inconclusive"


def test_policy_roundtrip_digest_and_validation() -> None:
    p = policy(cost_ratio_max=1.25)
    assert GatePolicy.from_dict(p.to_dict()) == p and p.digest == policy(cost_ratio_max=1.25).digest
    assert p.digest != policy().digest
    with pytest.raises(ValueError):
        policy(quality_mode="nope")
    with pytest.raises(ValueError):
        GatePolicy.from_dict({**p.to_dict(), "schema": "x"})


def test_confidence_mismatch_rejected() -> None:
    b, c = arms({"both": 20})
    cmp = compare(b, c, confidence=0.95, bootstrap_resamples=200)
    with pytest.raises(ValueError, match="confidence"):
        evaluate_gate(cmp, policy())


def test_simulated_gate_null_and_effect() -> None:
    p = policy(min_pairs=10)
    null = simulate_gate(p, 100, 0.5, 0.0, 0.3, n_sims=500, seed=1)
    bad = simulate_gate(p, 100, 0.5, -0.35, 0.5, n_sims=500, seed=1)
    assert null["kind"] == "simulation"
    # equal agents, discordance 0.3, n=100: non-inferiority at margin .10 usually passes
    assert null["verdict_rates"]["fail"] <= 0.02
    assert bad["verdict_rates"]["fail"] > 0.9
    assert bad["verdict_rates"]["pass"] == 0
