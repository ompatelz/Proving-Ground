"""Direct tests for the scorer result-line protocol and the gate's pure decision helpers."""

import json

import pytest

from proving_ground.analysis.gate import FAIL, INCONCLUSIVE, PASS, GatePolicy, quality_verdict
from proving_ground.analysis.validity import MIN_RESOLVED_PER_ARM_COST, cost_support
from proving_ground.scorer import MAX_CASES, MAX_NAME, CaseResult, parse_cases

MARK = "PG_RESULT:x:"


def _line(payload: object) -> list[str]:
    return [MARK + json.dumps(payload)]


def test_parse_cases_accepts_valid_line() -> None:
    cases = parse_cases(_line([{"name": "a", "status": "passed"}]), MARK)
    assert cases == (CaseResult("a", "passed"),)


@pytest.mark.parametrize(
    "lines",
    [
        [],  # no result line
        _line([{"name": "a", "status": "passed"}]) * 2,  # two result lines
        [MARK + "{not json"],
        _line({"name": "a", "status": "passed"}),  # not a list
        _line([]),  # empty list
        _line([{"name": "a"}]),  # missing status
        _line([{"name": "a", "status": "passed", "extra": 1}]),
        _line([{"name": "", "status": "passed"}]),
        _line([{"name": "n" * (MAX_NAME + 1), "status": "passed"}]),
        _line([{"name": "a", "status": "ok"}]),  # unknown status
        _line([{"name": "a", "status": "passed"}, {"name": "a", "status": "failed"}]),
        _line([{"name": str(i), "status": "passed"} for i in range(MAX_CASES + 1)]),
    ],
)
def test_parse_cases_rejects_protocol_violations(lines: list[str]) -> None:
    with pytest.raises(ValueError):
        parse_cases(lines, MARK)


def _policy(mode: str, margin: float) -> GatePolicy:
    return GatePolicy("t", mode, margin, 0.9, 10, 0.5)


def test_quality_verdict_boundaries() -> None:
    ni = _policy("noninferiority", 0.1)  # threshold -0.1
    assert quality_verdict(ni, -0.05, 0.2) == PASS
    assert quality_verdict(ni, -0.3, -0.2) == FAIL
    assert quality_verdict(ni, -0.1, 0.2) == INCONCLUSIVE  # lower == threshold is not a pass
    assert quality_verdict(ni, -0.3, -0.1) == INCONCLUSIVE  # upper == threshold is not a fail
    sup = _policy("superiority", 0.1)  # threshold +0.1
    assert quality_verdict(sup, 0.11, 0.4) == PASS
    assert quality_verdict(sup, -0.2, 0.05) == FAIL
    assert quality_verdict(sup, 0.0, 0.3) == INCONCLUSIVE


def test_cost_support_reasons() -> None:
    ok = {"complete": True}
    good = cost_support(ok, 40, (MIN_RESOLVED_PER_ARM_COST, MIN_RESOLVED_PER_ARM_COST), 0.9)
    assert good["supported"] and good["reasons"] == []
    bad = cost_support({"complete": False}, 5, (MIN_RESOLVED_PER_ARM_COST - 1, 50), 0.95)
    assert not bad["supported"]
    text = " | ".join(bad["reasons"])
    for needle in ("unvalidated_confidence", "cost_data_incomplete", "small_sample", "base <"):
        assert needle in text
    assert "candidate <" not in text
