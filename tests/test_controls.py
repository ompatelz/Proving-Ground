import os
import subprocess
from dataclasses import replace
from unittest.mock import patch

import pytest

from proving_ground.contracts import Submission, trial_id, validate_path
from proving_ground.scorer import DockerScorer
from proving_ground.synthetic import mock_submission, task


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


def test_docker_failure_is_not_agent_failure() -> None:
    with patch(
        "proving_ground.scorer.subprocess.run", return_value=subprocess.CompletedProcess([], 125)
    ):
        result = DockerScorer().score(task(), mock_submission("gold"))
    assert result.outcome == "infra_error"
    assert result.resolved is None


def test_timeout_attempts_container_cleanup() -> None:
    with patch("proving_ground.scorer.subprocess.run") as run:
        run.side_effect = [
            subprocess.CompletedProcess([], 0),
            subprocess.TimeoutExpired("docker", 1),
            subprocess.CompletedProcess([], 0),
        ]
        result = DockerScorer(timeout=1).score(task(), mock_submission("gold"))
    assert result.outcome == "scorer_timeout"
    assert run.call_args_list[-1].args[0][:3] == ["docker", "rm", "-f"]


def test_container_boundary_and_fresh_files() -> None:
    def execute(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[1] == "run":
            assert "--network=none" in command
            assert "--read-only" in command
            assert "--user=65534:65534" in command
            assert "--cap-drop=ALL" in command
            mounts = [value for value in command if value.startswith("type=bind")]
            assert len(mounts) == 2
            assert all(value.endswith(",readonly") for value in mounts)
        return subprocess.CompletedProcess(command, 0)

    with patch("proving_ground.scorer.subprocess.run", side_effect=execute):
        assert DockerScorer().score(task(), mock_submission("gold")).resolved is True


@pytest.mark.docker
@pytest.mark.skipif(os.environ.get("PG_DOCKER_TESTS") != "1", reason="opt-in real Docker controls")
@pytest.mark.parametrize("mode,expected", [("gold", True), ("empty", False), ("bad", False)])
def test_real_docker_controls(mode: str, expected: bool) -> None:
    result = DockerScorer().score(task(), mock_submission(mode))
    assert result.outcome == "completed", result.detail
    assert result.resolved is expected
