import pytest

from proving_ground.analysis import cohens_kappa, mcnemar_exact, newcombe_paired, wilson
from proving_ground.analysis.stats import quantile


def test_wilson_hand_values() -> None:
    lo, hi = wilson(8, 10)
    assert (lo, hi) == pytest.approx((0.4902, 0.9433), abs=1e-3)
    assert wilson(0, 10)[0] == 0.0 and wilson(0, 10)[1] == pytest.approx(0.2775, abs=1e-3)
    assert wilson(0, 0) == (0.0, 1.0)
    with pytest.raises(ValueError):
        wilson(3, 2)


def test_mcnemar_hand_values() -> None:
    assert mcnemar_exact(1, 6) == pytest.approx(0.125)  # 2*(1+7)/128
    assert mcnemar_exact(0, 5) == pytest.approx(0.0625)
    assert mcnemar_exact(3, 3) == 1.0
    assert mcnemar_exact(0, 0) == 1.0
    assert mcnemar_exact(2, 9) == pytest.approx(134 / 2048)


def test_newcombe_hand_worked_zero_difference() -> None:
    # both=8, neither=2: phi=0.6875 (continuity-corrected); worked by hand in docs/STATS.md
    d, lo, hi = newcombe_paired(8, 0, 0, 2)
    assert d == 0
    assert (lo, hi) == pytest.approx((-0.2355, 0.2355), abs=2e-3)
    d, lo, hi = newcombe_paired(40, 0, 0, 0)  # ceiling: A == 0 so phi == 0
    assert (lo, hi) == pytest.approx((-0.0876, 0.0876), abs=1e-3)


def test_quantile_and_kappa() -> None:
    assert quantile([1.0, 2.0, 3.0, 4.0], 0.5) == 2.5
    assert cohens_kappa(list("xxyy"), list("xyyy")) == pytest.approx(0.5)
    assert cohens_kappa(["a", "a"], ["a", "a"]) is None
