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


def _seeds(n_tasks: int, flips: int = 2) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    from analysis_helpers import row

    base = [row(f"t{i}", s, True) for i in range(n_tasks) for s in range(3)]
    cand = [row(f"t{i}", s, not (i < flips and s == 0)) for i in range(n_tasks) for s in range(3)]
    return base, cand


def test_repeated_seed_gate_pass_only_inside_validated_domain() -> None:
    b, c = _seeds(40)
    out = check_gate(b, c, policy(), bootstrap_resamples=200)
    assert out["comparison"]["estimate"]["method"] == "task_cluster_t_interval"
    assert out["gate"]["verdict"] == "pass"
    b, c = _seeds(12)  # same pattern, below the validated floor -> never a verdict
    g = check_gate(b, c, policy(min_pairs=5), bootstrap_resamples=200)["gate"]
    assert g["verdict"] == "inconclusive" and "unvalidated_small_sample" in g["reasons"][0]


def test_degenerate_repeated_seed_gate_is_inconclusive() -> None:
    b, c = _seeds(40, flips=0)  # every task difference is exactly 0
    g = check_gate(b, c, policy(), bootstrap_resamples=200)["gate"]
    assert g["verdict"] == "inconclusive"
    assert "degenerate_zero_variance" in " ".join(g["reasons"])
    assert g["evidence"]["ci"][1] > 0  # widened by the zero-event bound, not [0, 0]


def test_cost_gate_inconclusive_with_few_successes() -> None:
    # 40 tasks but only 5 resolved per arm: cost-per-resolved bootstrap is outside validated domain
    t = {"both": 5, "neither": 35}
    assert verdict(t, cost_ratio_max=1.25, cand_cost=3.0) == "inconclusive"


@pytest.mark.parametrize(
    "bad",
    [
        {"name": ""}, {"name": "   "}, {"name": 5},
        {"quality_margin": True}, {"quality_margin": float("nan")}, {"quality_margin": "0.1"},
        {"confidence": float("inf")}, {"confidence": True}, {"confidence": 1.0},
        {"min_pairs": 10.0}, {"min_pairs": True}, {"min_pairs": 0},
        {"max_excluded_fraction": float("nan")}, {"max_excluded_fraction": 1.5},
        {"max_undefined_resample_fraction": -0.1}, {"max_undefined_resample_fraction": 1.5},
        {"max_undefined_resample_fraction": float("nan")},
        {"max_undefined_resample_fraction": True},
        {"cost_ratio_max": float("inf")}, {"cost_ratio_max": float("nan")},
        {"cost_ratio_max": True}, {"cost_ratio_max": 0},
        {"schema": "pg-gate-policy/2"},
    ],
)  # fmt: skip
def test_policy_rejects_invalid_values(bad: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        policy(**bad)


def test_policy_from_dict_is_strict() -> None:
    d = policy().to_dict()
    assert GatePolicy.from_dict({k: v for k, v in d.items() if k != "cost_ratio_max"}) == policy()
    for bad in (
        {**d, "extra": 1}, {k: v for k, v in d.items() if k != "name"},
        {**d, "min_pairs": 10.0}, {**d, "name": " "}, {**d, "schema": "x"}, [],
    ):  # fmt: skip
        with pytest.raises(ValueError):
            GatePolicy.from_dict(bad)  # type: ignore[arg-type]


def test_unvalidated_confidence_gives_inconclusive_but_descriptive_comparison_works() -> None:
    b, c = arms({"both": 40})
    out = check_gate(b, c, policy(confidence=0.95), bootstrap_resamples=200)
    g, cmp = out["gate"], out["comparison"]
    assert g["verdict"] == "inconclusive" and "unvalidated_confidence" in " ".join(g["reasons"])
    assert cmp["estimate"]["ci"] is not None  # descriptive output still available
    assert cmp["design_support"]["validated_confidence_levels"] == [0.9]
    assert cmp["design_support"]["version"] == "design-validity/2"
    # the same data at the validated level still passes, and cost gating also needs the level
    assert verdict({"both": 40}) == "pass"
    g = check_gate(b, c, policy(confidence=0.99, cost_ratio_max=1.25), bootstrap_resamples=200)
    assert g["comparison"]["cost"]["validation"]["supported"] is False
