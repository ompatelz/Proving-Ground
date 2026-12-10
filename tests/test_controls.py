import io
import os
import subprocess
from dataclasses import replace
from unittest.mock import patch

import pytest

from proving_ground.contracts import Submission, trial_id, validate_path
from proving_ground.scorer import (
    MAX_RESULT_LINE,
    CaseResult,
    DockerScorer,
    _collect_marker_lines,
)
from proving_ground.synthetic import mock_submission, task

DOCKER_ONLY = pytest.mark.skipif(
    os.environ.get("PG_DOCKER_TESTS") != "1", reason="opt-in real Docker controls"
)


@pytest.mark.parametrize("path", ["../escape", "/absolute", "C:/drive", "a\\b", "a//b", "./a"])
def test_unsafe_paths_rejected(path: str) -> None:
    with pytest.raises(ValueError):
        validate_path(path)


def test_trial_identity_tracks_inputs() -> None:
    fixture = task()
    assert trial_id(fixture, "mock-v1", 0) == trial_id(fixture, "mock-v1", 0)
    assert trial_id(fixture, "mock-v1", 0) != trial_id(fixture, "mock-v1", 1)
    assert trial_id(fixture, "mock-v1", 0) != trial_id(
        replace(fixture, scorer=fixture.scorer + "\n"), "mock-v1", 0
    )


@pytest.mark.parametrize("path", ["score.py", "../solution.py", "/solution.py"])
def test_tampering_does_not_launch_docker(path: str) -> None:
    with patch("proving_ground.scorer.subprocess.run") as run:
        result = DockerScorer().score(task(), Submission(((path, "pass"),)))
    assert result.outcome == "invalid_submission"
    assert result.resolved is None
    run.assert_not_called()


def test_duplicate_replacement_rejected() -> None:
    with pytest.raises(ValueError):
        Submission((("solution.py", "a"), ("solution.py", "b"))).apply(task())


def _engine_ready() -> object:
    return patch(
        "proving_ground.scorer.subprocess.run",
        return_value=subprocess.CompletedProcess([], 0),
    )


def test_docker_failure_is_not_agent_failure() -> None:
    with _engine_ready(), patch("proving_ground.scorer.run_container", return_value=(125, [])):
        result = DockerScorer().score(task(), mock_submission("gold"))
    assert result.outcome == "infra_error"
    assert result.resolved is None


def test_timeout_attempts_container_cleanup() -> None:
    expired = subprocess.TimeoutExpired("docker", 1)
    with patch("proving_ground.scorer.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess([], 0)
        with patch("proving_ground.scorer.run_container", side_effect=expired):
            result = DockerScorer(timeout=1).score(task(), mock_submission("gold"))
    assert result.outcome == "scorer_timeout"
    assert run.call_args_list[-1].args[0][:3] == ["docker", "rm", "-fv"]


def test_container_boundary_and_structured_result() -> None:
    def execute(command: list[str], marker: str, timeout: int) -> tuple[int, list[str]]:
        assert "--network=none" in command
        assert "--read-only" in command
        assert "--user=65534:65534" in command
        assert "--cap-drop=ALL" in command
        mounts = [value for value in command if value.startswith("type=bind")]
        assert len(mounts) == 2
        assert all(value.endswith(",readonly") for value in mounts)
        assert f"PG_MARKER={marker}" in command
        return 0, [marker + '[{"name":"t.a","status":"passed"}]']

    with _engine_ready(), patch("proving_ground.scorer.run_container", side_effect=execute):
        result = DockerScorer().score(task(), mock_submission("gold"))
    assert result.resolved is True
    assert result.cases == (CaseResult("t.a", "passed"),)


PASSED_A = '{"name":"a","status":"passed"}'


@pytest.mark.parametrize(
    "payload",
    [
        None,
        "[]",
        "not json",
        f"[{PASSED_A}]|duplicate-line",
        '[{"name":"a","status":"maybe"}]',
        f'[{PASSED_A},{{"name":"a","status":"failed"}}]',
        '[{"name":"a","status":"passed","extra":1}]',
        "|deep",
        "|oversize",
    ],
)
def test_protocol_violations_never_resolve(payload: str | None) -> None:
    def execute(command: list[str], marker: str, timeout: int) -> tuple[int, list[str]]:
        if payload is None:
            return 0, []
        if payload.endswith("|duplicate-line"):
            line = marker + payload.split("|")[0]
            return 0, [line, line]
        if payload == "|oversize":
            return 0, [""]
        if payload == "|deep":
            return 0, [marker + "[" * 100_000]
        return 0, [marker + payload]

    with _engine_ready(), patch("proving_ground.scorer.run_container", side_effect=execute):
        result = DockerScorer().score(task(), mock_submission("gold"))
    assert result.outcome == "completed"
    assert result.resolved is False
    assert "no valid result" in result.detail


@pytest.mark.parametrize("status", ["failed", "error", "skipped"])
def test_any_non_passing_case_is_unresolved(status: str) -> None:
    body = f'[{PASSED_A},{{"name":"b","status":"{status}"}}]'

    def execute(command: list[str], marker: str, timeout: int) -> tuple[int, list[str]]:
        return 0, [marker + body]

    with _engine_ready(), patch("proving_ground.scorer.run_container", side_effect=execute):
        result = DockerScorer().score(task(), mock_submission("gold"))
    assert result.resolved is False
    assert len(result.cases) == 2


def test_nonzero_exit_overrides_all_passed_cases() -> None:
    def execute(command: list[str], marker: str, timeout: int) -> tuple[int, list[str]]:
        return 1, [marker + f"[{PASSED_A}]"]

    with _engine_ready(), patch("proving_ground.scorer.run_container", side_effect=execute):
        assert DockerScorer().score(task(), mock_submission("gold")).resolved is False


def test_collector_keeps_only_bounded_marker_lines() -> None:
    marker = "PG_RESULT:x:"
    big = b"junk" * (MAX_RESULT_LINE // 4 + 10) + b"\n"
    stream = io.BytesIO(b"noise\n" + big + marker.encode() + b"[1]\r\n" + b"tail")
    sink: list[str] = []
    _collect_marker_lines(stream, marker, sink)
    assert sink == [marker + "[1]"]
    oversize = io.BytesIO(marker.encode() + b"a" * (MAX_RESULT_LINE + 5) + b"\nafter\n")
    sink = []
    _collect_marker_lines(oversize, marker, sink)
    assert sink == [""]


NOISY_SCORER = (
    "import unittest\n"
    "from solution import add\n"
    "print('x' * 5_000_000)\n"
    "class C(unittest.TestCase):\n"
    "    def test_a(self):\n"
    "        self.assertEqual(add(2, 3), 5)\n"
    "    def test_b(self):\n"
    "        self.assertEqual(add(0, 0), 0)\n"
)


@pytest.mark.docker
@DOCKER_ONLY
@pytest.mark.parametrize("mode,expected", [("gold", True), ("empty", False), ("bad", False)])
def test_real_docker_controls(mode: str, expected: bool) -> None:
    result = DockerScorer().score(task(), mock_submission(mode))
    assert result.outcome == "completed", result.detail
    assert result.resolved is expected


@pytest.mark.docker
@DOCKER_ONLY
def test_real_docker_reports_per_test_outcomes() -> None:
    gold = DockerScorer().score(task(), mock_submission("gold"))
    assert {c.name: c.status for c in gold.cases} == {
        "pg_task_score.Checks.test_fail_to_pass": "passed",
        "pg_task_score.Checks.test_pass_to_pass": "passed",
    }
    bad = DockerScorer().score(task(), mock_submission("bad"))
    assert {c.name.rsplit(".", 1)[1]: c.status for c in bad.cases} == {
        "test_fail_to_pass": "failed",
        "test_pass_to_pass": "passed",
    }
    assert bad.resolved is False


@pytest.mark.docker
@DOCKER_ONLY
def test_real_docker_import_error_and_noisy_output() -> None:
    broken = Submission((("solution.py", "raise RuntimeError('boom')\n"),))
    result = DockerScorer().score(task(), broken)
    assert result.outcome == "completed" and result.resolved is False
    assert any(c.status == "error" for c in result.cases)
    noisy = replace(task(), scorer=NOISY_SCORER)
    gold = DockerScorer().score(noisy, mock_submission("gold"))
    assert gold.resolved is True, gold.detail
