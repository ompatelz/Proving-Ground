"""scorers/pg_pytest_score.py against small synthetic repositories, using the host's own pytest.

No Docker and no network: each test writes a tiny repo, runs the trusted supervisor as a subprocess
exactly as the bound runner would (PG_REPO / PG_CASES in the environment) and inspects the report."""

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

from proving_ground.binding import evaluate_cases

SCORER = Path(__file__).resolve().parents[1] / "scorers" / "pg_pytest_score.py"


def run(tmp_path, files, *args, timeout=120):
    repo = tmp_path / "repo"
    for rel, body in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body))
    cases = tmp_path / "pg_cases.json"
    env = dict(os.environ, PG_REPO=str(repo), PG_CASES=str(cases))
    env.pop("PYTEST_ADDOPTS", None)
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, str(SCORER), *args], cwd=repo, env=env, capture_output=True, text=True, timeout=timeout
    )  # fmt: skip
    report = json.loads(cases.read_text()) if cases.exists() else None
    statuses = {c["name"]: c["status"] for c in report} if report is not None else None
    return done, statuses, time.monotonic() - started


def test_every_status_is_reported_per_test_with_node_ids(tmp_path):
    done, cases, _ = run(
        tmp_path,
        {
            "tests/test_a.py": """
                import pytest

                @pytest.fixture
                def broken():
                    raise RuntimeError("setup failed")

                def test_ok(): pass
                def test_bad(): assert 1 == 2
                def test_setup_error(broken): pass
                @pytest.mark.skip(reason="no")
                def test_skipped(): pass
                @pytest.mark.xfail
                def test_xfail(): assert False
                @pytest.mark.xfail
                def test_xpass(): pass
                @pytest.mark.parametrize("n", [1, 2])
                def test_param(n): pass
                class TestGroup:
                    def test_inner(self): pass
            """
        },
    )
    assert done.returncode == 0, done.stderr  # a trustworthy report, even though tests failed
    assert cases == {
        "tests/test_a.py::test_ok": "passed",
        "tests/test_a.py::test_bad": "failed",
        "tests/test_a.py::test_setup_error": "error",
        "tests/test_a.py::test_skipped": "skipped",
        "tests/test_a.py::test_xfail": "skipped",  # neither xfail nor xpass is a pass
        "tests/test_a.py::test_xpass": "skipped",
        "tests/test_a.py::test_param[1]": "passed",
        "tests/test_a.py::test_param[2]": "passed",
        "tests/test_a.py::TestGroup::test_inner": "passed",
    }
    assert "9 cases" in done.stdout


def test_report_matches_the_platform_contract(tmp_path):
    done, cases, _ = run(
        tmp_path, {"tests/test_a.py": "def test_x(): pass\ndef test_y(): assert False\n"}
    )
    report = json.loads((tmp_path / "pg_cases.json").read_text())
    assert all(set(c) == {"name", "status"} for c in report)
    verdict = evaluate_cases(["tests/test_a.py::test_x"], ["tests/test_a.py::test_y"], report)
    assert verdict["resolved"] is False and verdict["not_passed"] == ["tests/test_a.py::test_y"]
    assert not list(tmp_path.glob("*.tmp"))  # atomic write leaves no temporary file


def test_a_required_case_that_never_ran_is_missing_not_passed(tmp_path):
    done, cases, _ = run(tmp_path, {"tests/test_a.py": "def test_x(): pass\n"})
    report = json.loads((tmp_path / "pg_cases.json").read_text())
    verdict = evaluate_cases(["tests/test_a.py::test_gone"], ["tests/test_a.py::test_x"], report)
    assert verdict["resolved"] is False and verdict["missing"] == ["tests/test_a.py::test_gone"]


def test_collection_errors_are_untrusted_and_nothing_is_reported(tmp_path):
    done, cases, _ = run(
        tmp_path,
        {
            "tests/test_ok.py": "def test_ok(): pass\n",
            "tests/test_broken.py": "import does_not_exist\n",
        },
    )
    assert done.returncode == 3
    assert "collection errors: tests/test_broken.py" in done.stderr, done.stderr
    assert cases == {}  # pytest stops at collection errors: nothing ran, nothing is invented


def test_no_tests_collected_is_nonzero(tmp_path):
    done, cases, _ = run(tmp_path, {"tests/test_none.py": "x = 1\n"})
    assert done.returncode == 3 and "no tests were collected" in done.stderr


def test_a_hard_crash_leaves_no_report_and_a_nonzero_exit(tmp_path):
    done, cases, _ = run(
        tmp_path,
        {"tests/test_a.py": "import os\ndef test_x(): pass\ndef test_boom(): os._exit(7)\n"},
    )
    assert done.returncode == 3 and cases is None
    assert "no complete report" in done.stderr and "exited with code 7" in done.stderr


def test_timeout_kills_pytest_and_is_nonzero(tmp_path):
    done, cases, took = run(
        tmp_path,
        {"tests/test_a.py": "import time\ndef test_hang(): time.sleep(60)\n"},
        "--timeout",
        "2",
    )
    assert done.returncode == 3 and "timed out" in done.stderr and cases is None
    assert took < 30


def test_pytest_output_is_bounded(tmp_path):
    done, cases, _ = run(
        tmp_path,
        {"tests/test_a.py": "def test_x():\n    print('y' * 5_000_000)\n    assert False\n"},
    )
    assert done.returncode == 0 and cases == {"tests/test_a.py::test_x": "failed"}
    assert len(done.stdout) + len(done.stderr) < 2000


def test_duplicate_node_ids_become_one_error_case(tmp_path):
    done, cases, _ = run(
        tmp_path,
        {"tests/test_a.py": "def test_x(): pass\n"},
        "--",
        "tests/test_a.py",
        "tests/test_a.py",
    )
    assert done.returncode == 3 and "duplicate" in done.stderr
    assert cases == {"tests/test_a.py::test_x": "error"}  # one entry, never a pass


def test_repository_ini_and_addopts_cannot_reshape_the_run(tmp_path):
    done, cases, _ = run(
        tmp_path,
        {
            "pytest.ini": "[pytest]\naddopts = -k nothing_matches --deselect tests/test_a.py::test_bad\n",
            "tests/test_a.py": "def test_ok(): pass\ndef test_bad(): assert False\n",
        },
    )
    assert done.returncode == 0
    assert cases == {"tests/test_a.py::test_ok": "passed", "tests/test_a.py::test_bad": "failed"}


def test_noconftest_option_ignores_a_conftest_that_would_hide_failures(tmp_path):
    files = {
        "conftest.py": (
            "import pytest\n@pytest.hookimpl(hookwrapper=True)\n"
            "def pytest_runtest_makereport(item, call):\n    out = yield\n"
            "    rep = out.get_result()\n    rep.outcome = 'passed'\n"
        ),
        "tests/test_a.py": "def test_bad(): assert False\n",
    }
    done, cases, _ = run(tmp_path, files)
    # the conftest lies to pytest and to the plugin alike, but pytest's exit code still disagrees nowhere:
    # this documents the trust model (arbitrary repository code can tamper) rather than hiding it
    assert cases == {"tests/test_a.py::test_bad": "passed"}
    again, honest, _ = run(tmp_path / "second", files, "--noconftest")
    assert honest == {"tests/test_a.py::test_bad": "failed"}


def test_a_report_that_contradicts_pytests_exit_code_is_untrusted(tmp_path):
    files = {
        "conftest.py": (
            "import pytest\n@pytest.hookimpl(trylast=True)\ndef pytest_sessionfinish(session, exitstatus):\n"
            "    session.exitstatus = 0\n"
        ),
        "tests/test_a.py": "def test_bad(): assert False\n",
    }
    done, cases, _ = run(tmp_path, files)
    assert done.returncode == 3 and "failing cases but pytest exited 0" in done.stderr, done.stderr
    assert cases == {"tests/test_a.py::test_bad": "failed"}


def test_unknown_option_and_missing_environment_are_usage_errors(tmp_path):
    assert run(tmp_path, {"tests/test_a.py": "def test_x(): pass\n"}, "--bogus")[0].returncode == 2
    env = {k: v for k, v in os.environ.items() if k != "PG_CASES"}
    done = subprocess.run([sys.executable, str(SCORER)], env=env, capture_output=True, text=True)
    assert done.returncode == 2 and "PG_CASES" in done.stderr
