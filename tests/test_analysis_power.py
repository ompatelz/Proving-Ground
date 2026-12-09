import pytest

from proving_ground.analysis import exact_power, mde, simulate_power
from proving_ground.analysis.power import cell_probs, discordance_from_correlation


def test_exact_power_hand_values() -> None:
    assert exact_power(10, 0.5, 0.0, 1.0) == pytest.approx(22 / 1024)  # b in {0,1,9,10}
    assert (
        exact_power(5, 0.0, 1.0, 1.0) == 0.0
    )  # p = 1/16 > .05 even if all 5 discordant go one way
    assert exact_power(6, 0.0, 1.0, 1.0) == pytest.approx(1.0)  # p = 1/32 <= .05


def test_infeasible_assumptions_rejected() -> None:
    with pytest.raises(ValueError):
        cell_probs(0.5, 0.3, 0.2)  # discordance smaller than |effect|
    with pytest.raises(ValueError):
        cell_probs(0.9, 0.2, 0.6)


def test_correlation_to_discordance() -> None:
    assert discordance_from_correlation(0.5, 0.5, 1.0) == pytest.approx(0.0)
    assert discordance_from_correlation(0.5, 0.5, 0.0) == pytest.approx(0.5)


@pytest.mark.parametrize("effect", [0.0, 0.15, 0.25])
def test_simulation_matches_exact_within_mc_error(effect: float) -> None:
    exact = exact_power(30, 0.5, effect, 0.4)
    sim = simulate_power(30, 0.5, effect, 0.4, n_sims=3000, seed=11)
    assert sim["kind"] == "simulation" and sim["seed"] == 11
    assert abs(sim["rejection_rate"] - exact) <= 4 * sim["mc_se"] + 1e-9
    if effect == 0:
        assert exact <= 0.05  # exact test is conservative under the null


def test_mde_exact_vs_simulation_and_assumption_sensitivity() -> None:
    e = mde(40, 0.5, 0.3, step=0.01)
    assert e["kind"] == "exact_calculation" and 0.1 < e["mde"] < 0.4
    assert e["power_at_mde"] >= 0.8
    sim = simulate_power(40, 0.5, e["mde"], 0.3, n_sims=3000, seed=3)
    assert abs(sim["rejection_rate"] - e["power_at_mde"]) <= 4 * sim["mc_se"] + 1e-9
    # more discordance (less correlated arms) => larger MDE for the same n
    assert mde(40, 0.5, 0.5, step=0.01)["mde"] > e["mde"]
    s = mde(40, 0.5, 0.3, step=0.02, method="simulation", n_sims=400, seed=5)
    assert s["kind"] == "simulation" and s["mde"] is not None
    assert mde(5, 0.5, 0.3)["mde"] is None  # nothing detectable at n=5


def test_repeated_seed_power_is_deterministic_and_sane() -> None:
    from proving_ground.analysis.power import simulate_power_repeated_seed as sim

    kw = dict(task_concentration=2.0, effect_sd=0.1, n_sims=400, seed=3)
    a = sim(30, 3, 0.5, 0.0, **kw)  # type: ignore[arg-type]
    assert a == sim(30, 3, 0.5, 0.0, **kw)  # type: ignore[arg-type]
    assert a["kind"] == "simulation" and a["assumptions"]["task_concentration"] == 2.0
    assert a["rejection_rate"] <= 0.05 + 4 * a["mc_se"] + 0.02  # null: near alpha
    big = sim(30, 3, 0.5, 0.3, **kw)  # type: ignore[arg-type]
    assert big["rejection_rate"] > 0.8 and big["rejection_rate"] > a["rejection_rate"]


def test_mde_for_comparison_status_never_substitutes_single_seed() -> None:
    from analysis_helpers import arms, row

    from proving_ground.analysis import compare
    from proving_ground.analysis.power import mde_for_comparison

    b, c = arms({"both": 10, "neither": 10, "candidate_only": 5})
    single = compare(b, c, confidence=0.9, bootstrap_resamples=100)
    assert mde_for_comparison(single)["status"] == "unavailable"
    ok = mde_for_comparison(single, discordance=0.3)
    assert ok["status"] == "available" and ok["design"] == "single_seed_exact_mcnemar"
    bm = [row(f"t{i}", s, i % 2 == 0) for i in range(6) for s in range(3)]
    multi = compare(bm, bm, confidence=0.9, bootstrap_resamples=100)
    u = mde_for_comparison(multi, discordance=0.3)  # single-seed assumption must not be accepted
    assert u["status"] == "unavailable" and "task_concentration" in u["reason"]
    av = mde_for_comparison(multi, task_concentration=2.0, effect_sd=0.1, n_sims=50, step=0.2)
    assert av["status"] == "available" and av["design"] == "repeated_seed_cluster_simulation"
