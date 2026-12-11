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

import pytest

from proving_ground.binding import evaluate_cases

SCORER = Path(__file__).resolve().parents[1] / "scorers" / "pg_pytest_score.py"


def run(tmp_path, files, *args, timeout=120, env=None):
    repo = tmp_path / "repo"
    for rel, body in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body))
    cases = tmp_path / "pg_cases.json"
    env = dict(os.environ, PG_REPO=str(repo), PG_CASES=str(cases), **(env or {}))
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
    assert "collection errors (1): tests/test_broken.py" in done.stderr, done.stderr
    assert (
        cases is None
    )  # untrusted runs leave no PG_CASES behind; pytest ran nothing and nothing is invented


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


def test_duplicate_node_ids_are_untrusted_and_never_a_pass(tmp_path):
    files = {
        "conftest.py": "def pytest_collection_modifyitems(items):\n    items.extend(list(items))\n",
        "tests/test_a.py": "def test_x(): pass\n",
    }  # every test runs twice, whatever the pytest version does with repeated arguments
    done, cases, _ = run(tmp_path, files)
    assert done.returncode == 3 and "duplicate test ids: tests/test_a.py::test_x" in done.stderr, (
        done.stderr
    )
    assert cases is None  # untrusted: no report is written, and a duplicate is never a pass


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
    assert done.returncode == 3 and "plugin recorded pytest exit status 1" in done.stderr, (
        done.stderr
    )
    assert cases is None


def test_unknown_option_and_missing_environment_are_usage_errors(tmp_path):
    assert run(tmp_path, {"tests/test_a.py": "def test_x(): pass\n"}, "--bogus")[0].returncode == 2
    env = {k: v for k, v in os.environ.items() if k != "PG_CASES"}
    done = subprocess.run([sys.executable, str(SCORER)], env=env, capture_output=True, text=True)
    assert done.returncode == 2 and "PG_CASES" in done.stderr


# --- hardening: timeout argument, untrusted report, size caps, process tree, environment -------------


def _load_scorer_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("pg_pytest_score_under_test", SCORER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


scorer = _load_scorer_module()


@pytest.mark.parametrize(
    "value", ["", "abc", "true", "True", "nan", "inf", "-1", "0", "0.0", "3601", "1e3", "+5", " 5"]
)
def test_bad_timeout_is_a_usage_error_and_pytest_never_starts(tmp_path, value):
    sentinel = tmp_path / "pytest_ran"
    files = {"tests/test_a.py": f"open({str(sentinel)!r}, 'w').close()\ndef test_x(): pass\n"}
    done, cases, _ = run(tmp_path, files, "--timeout", value)
    assert done.returncode == 2 and "--timeout" in done.stderr, done.stderr
    assert not sentinel.exists() and cases is None


def test_missing_timeout_value_is_a_usage_error(tmp_path):
    done, cases, _ = run(tmp_path, {"tests/test_a.py": "def test_x(): pass\n"}, "--timeout")
    assert done.returncode == 2 and "--timeout" in done.stderr and cases is None


def test_sensible_timeout_values_are_accepted():
    assert scorer._parse_timeout("120") == 120.0 and scorer._parse_timeout("0.5") == 0.5
    assert scorer._parse_timeout(str(int(scorer.MAX_TIMEOUT))) == scorer.MAX_TIMEOUT


def _write_report(tmp_path, raw):
    path = tmp_path / "report.json"
    path.write_bytes(raw if isinstance(raw, bytes) else json.dumps(raw).encode())
    return str(path)


GOOD = {
    "complete": True, "exitstatus": 0, "cases": {"t.py::a": "passed"}, "duplicates": [],
    "collection_errors": [], "collection_error_count": 0, "dropped": 0,
}  # fmt: skip


def test_a_well_formed_report_loads(tmp_path):
    report, why = scorer._load_report(_write_report(tmp_path, GOOD))
    assert why is None and report["cases"] == {"t.py::a": "passed"}


@pytest.mark.parametrize(
    "raw, fragment",
    [
        (b"", "not valid JSON"),
        (b"\xff\xfe not utf-8", "not valid JSON"),
        (b'{"complete": true, "complete": true}', "not valid JSON"),  # duplicate key
        (b"[" * 200_000, "not valid JSON"),  # nesting bomb: RecursionError, not a traceback
        (b" " * (scorer.REPORT_CAP + 1), "larger than"),
        (b"[]", "wrong shape"),
        (json.dumps({**GOOD, "cases": []}).encode(), "cases are not an object"),
        (json.dumps({**GOOD, "cases": {"t.py::a": "banana"}}).encode(), "bad case name or status"),
        (json.dumps({**GOOD, "cases": {"t.py::a": 7}}).encode(), "bad case name or status"),
        (json.dumps({**GOOD, "cases": {"": "passed"}}).encode(), "bad case name or status"),
        (json.dumps({**GOOD, "cases": {"x" * 1001: "passed"}}).encode(), "bad case name or status"),
        (json.dumps({**GOOD, "complete": False}).encode(), "not marked complete"),
        (json.dumps({**GOOD, "exitstatus": True}).encode(), "not marked complete or has a bad exit"),
        (json.dumps({**GOOD, "exitstatus": "0"}).encode(), "not marked complete or has a bad exit"),
        (json.dumps({**GOOD, "duplicates": ["unknown"]}).encode(), "duplicates are malformed"),
        (json.dumps({**GOOD, "collection_errors": "x"}).encode(), "collection errors are malformed"),
        (json.dumps({**GOOD, "dropped": -1}).encode(), "dropped is malformed"),
        (json.dumps({**GOOD, "extra": 1}).encode(), "wrong shape"),
        (json.dumps({k: v for k, v in GOOD.items() if k != "dropped"}).encode(), "wrong shape"),
    ],
    ids=['empty', 'not-utf8', 'duplicate-key', 'nesting-bomb', 'oversize', 'list', 'cases-list', 'status-banana', 'status-int', 'empty-name', 'long-name', 'incomplete', 'exit-bool', 'exit-str', 'dup-unknown', 'errors-str', 'dropped-negative', 'extra-key', 'missing-key'],
)  # fmt: skip
def test_malformed_untrusted_reports_are_rejected_cleanly(tmp_path, raw, fragment):
    report, why = scorer._load_report(_write_report(tmp_path, raw))
    assert report is None and fragment in why


def test_a_missing_report_is_rejected(tmp_path):
    report, why = scorer._load_report(str(tmp_path / "absent.json"))
    assert report is None and "no complete report" in why


def test_recorder_caps_count_and_encoded_bytes_and_never_invents_cases():
    class R:
        def __init__(self, nodeid):
            self.nodeid, self.when, self.outcome = nodeid, "call", "passed"
            self.skipped = False

    rec = scorer._Recorder("unused")
    for i in range(scorer.MAX_CASES + 5):
        rec.pytest_runtest_logreport(R(f"t.py::t{i}"))
    assert len(rec.results) == scorer.MAX_CASES and len(rec.dropped_ids) == 5
    rec = scorer._Recorder("unused")
    rec.pytest_runtest_logreport(R("x" * (scorer.MAX_NAME + 1)))
    assert (
        not rec.results and len(rec.dropped_ids) == 1
    )  # an over-long id is counted, never truncated into another name
    rec = scorer._Recorder("unused")
    per_case = scorer._cost("x" * 900)
    for i in range(scorer.OUT_CAP // per_case + 10):
        rec.pytest_runtest_logreport(R(f"{i:05d}" + "x" * 895))
    assert len(rec.dropped_ids) >= 9 and rec.out_bytes <= scorer.OUT_CAP
    assert (
        len(
            json.dumps(
                [{"name": n, "status": "passed"} for n in rec.results], separators=(",", ":")
            )
        )
        <= scorer.OUT_CAP
    )


def _lying_conftest(payload_expr):
    return (
        "import os, pytest\n@pytest.hookimpl(trylast=True)\n"
        "def pytest_sessionfinish(session, exitstatus):\n"
        f"    open(os.environ['PG_PYTEST_REPORT'], 'wb').write({payload_expr})\n"
    )


@pytest.mark.parametrize(
    "payload_expr, fragment",
    [
        ("b'x' * 9_000_000", "larger than"),
        ("b'[' * 300000", "not valid JSON"),
        ("b'{\"cases\": {}}'", "wrong shape"),
        (
            'b\'{"complete":true,"exitstatus":0,"cases":{"tests/test_a.py::test_x":"banana"},'
            '"duplicates":[],"collection_errors":[],"collection_error_count":0,"dropped":0}\'',
            "bad case name or status",
        ),
    ],
)
def test_a_forged_report_exits_3_with_no_cases_file_and_no_traceback(
    tmp_path, payload_expr, fragment
):
    files = {
        "conftest.py": _lying_conftest(payload_expr),
        "tests/test_a.py": "def test_x(): pass\n",
    }
    done, cases, _ = run(tmp_path, files)
    assert done.returncode == 3 and cases is None
    assert fragment in done.stderr and "Traceback" not in done.stderr.split("pg_pytest_score:")[-1]


def test_too_many_bytes_of_case_names_is_untrusted_not_silently_dropped(tmp_path):
    files = {
        "tests/test_big.py": (
            "import pytest\n"
            "@pytest.mark.parametrize('n', range(5600), ids=lambda n: 'x' * 800 + str(n))\n"
            "def test_x(n): pass\n"
        )
    }
    done, cases, _ = run(tmp_path, files, timeout=300)
    assert done.returncode == 3 and cases is None
    assert "cases were dropped" in done.stderr, done.stderr[-600:]


def alive(pid):
    if os.name == "posix":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        try:  # a zombie is dead for our purposes
            return Path(f"/proc/{pid}/stat").read_text().split(") ")[-1][0] != "Z"
        except OSError:
            return True
    out = subprocess.run(
        ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True
    ).stdout
    return str(pid) in out


def wait_gone(pid, seconds=15):
    deadline = time.monotonic() + seconds
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(0.2)
    return not alive(pid)


def _child_files(tmp_path, tail):
    pidfile = tmp_path / "child.pid"
    spawn = (
        "import subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(child.pid))\n"
    )
    return pidfile, {"tests/test_a.py": f"def test_x():\n    exec({spawn!r})\n{tail}"}


def test_background_child_of_a_test_does_not_survive_normal_completion(tmp_path):
    pidfile, files = _child_files(tmp_path, "")
    done, cases, _ = run(tmp_path, files)
    assert done.returncode == 0 and cases == {"tests/test_a.py::test_x": "passed"}
    assert wait_gone(int(pidfile.read_text()))


def test_background_child_does_not_survive_a_timeout(tmp_path):
    pidfile, files = _child_files(tmp_path, "    import time; time.sleep(120)\n")
    done, cases, _ = run(
        tmp_path, files, "--timeout", "25"
    )  # generous: a slow start must not hide the check
    assert done.returncode == 3 and "timed out" in done.stderr and cases is None
    assert pidfile.exists(), (
        "the test never started its child within the timeout: " + done.stderr[-300:]
    )
    assert wait_gone(int(pidfile.read_text()))


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal delivery")
def test_sigterm_to_the_scorer_removes_pytest_and_its_children(tmp_path):
    import signal

    pidfile, files = _child_files(tmp_path, "    import time; time.sleep(120)\n")
    repo = tmp_path / "repo"
    for rel, body in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(body)
    env = dict(os.environ, PG_REPO=str(repo), PG_CASES=str(tmp_path / "pg_cases.json"))
    proc = subprocess.Popen(
        [sys.executable, str(SCORER)], cwd=repo, env=env, stderr=subprocess.PIPE, text=True
    )
    deadline = time.monotonic() + 60
    while not pidfile.exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    child = int(pidfile.read_text())
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(30) == 128 + signal.SIGTERM
    assert wait_gone(child) and not (tmp_path / "pg_cases.json").exists()


def test_ambient_pytest_environment_and_a_shadowing_repo_file_cannot_reshape_the_run(tmp_path):
    files = {
        "pg_pytest_score.py": "raise RuntimeError('repository file posing as the reporter')\n",
        "tests/test_a.py": "def test_ok(): pass\ndef test_bad(): assert False\n",
    }
    done, cases, _ = run(
        tmp_path,
        files,
        env={"PYTEST_ADDOPTS": "-k nothing_matches", "PYTEST_PLUGINS": "no_such_plugin_module"},
    )
    assert done.returncode == 0, done.stderr
    assert cases == {"tests/test_a.py::test_ok": "passed", "tests/test_a.py::test_bad": "failed"}


@pytest.mark.skipif(os.name != "nt", reason="Windows interrupt delivery")
def test_ctrl_break_to_the_scorer_removes_pytest_and_its_children_on_windows(tmp_path):
    import signal

    pidfile, files = _child_files(tmp_path, "    import time; time.sleep(120)\n")
    repo = tmp_path / "repo"
    for rel, body in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(body)
    env = dict(os.environ, PG_REPO=str(repo), PG_CASES=str(tmp_path / "pg_cases.json"))
    proc = subprocess.Popen(
        [sys.executable, str(SCORER)], cwd=repo, env=env, stderr=subprocess.PIPE, text=True,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
    )  # fmt: skip
    deadline = time.monotonic() + 90
    while not pidfile.exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    child = int(pidfile.read_text())
    proc.send_signal(signal.CTRL_BREAK_EVENT)
    assert proc.wait(60) == 128 + signal.SIGBREAK
    assert wait_gone(child) and not (tmp_path / "pg_cases.json").exists()


def test_third_party_plugins_load_only_with_the_explicit_opt_in(tmp_path):
    dist = tmp_path / "plugins"
    info = dist / "pgprobe_plugin-1.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: pgprobe-plugin\nVersion: 1.0\n")
    (info / "entry_points.txt").write_text("[pytest11]\npgprobe = pgprobe_mod\n")
    mark = tmp_path / "plugin_loaded"
    (dist / "pgprobe_mod.py").write_text(
        f"def pytest_configure(config):\n    open({str(mark)!r}, 'w').close()\n"
    )
    files = {"tests/test_a.py": "def test_x(): pass\n"}
    env = {"PYTHONPATH": str(dist)}
    done, cases, _ = run(tmp_path / "off", files, env=env)
    assert done.returncode == 0 and cases == {"tests/test_a.py::test_x": "passed"}
    assert not mark.exists()  # default: ambient plugins are not loaded
    done, cases, _ = run(tmp_path / "on", files, "--plugins", env=env)
    assert done.returncode == 0 and cases == {"tests/test_a.py::test_x": "passed"}
    assert mark.exists()  # explicit opt-in loads them


def test_repository_files_named_like_stdlib_or_pytest_cannot_shadow_trusted_imports(tmp_path):
    files = {
        "json.py": "raise RuntimeError('repository json.py')\n",
        "pytest.py": "raise RuntimeError('repository pytest.py')\n",
        "importlib.py": "raise RuntimeError('repository importlib.py')\n",
        "tests/test_a.py": "def test_ok(): pass\ndef test_bad(): assert False\n",
    }
    done, cases, _ = run(tmp_path, files)
    assert done.returncode == 0, done.stderr
    assert cases == {"tests/test_a.py::test_ok": "passed", "tests/test_a.py::test_bad": "failed"}


def test_recorder_flags_a_repeated_phase_as_a_duplicate_and_counts_dropped_cases_once():
    class R:
        def __init__(self, nodeid, when):
            self.nodeid, self.when, self.outcome, self.skipped = nodeid, when, "passed", False

    rec = scorer._Recorder("unused")
    for when in (
        "setup",
        "call",
        "teardown",
        "call",
    ):  # the same node id reports its call phase twice
        rec.pytest_runtest_logreport(R("t.py::a", when))
    assert rec.duplicates == {"t.py::a"}
    rec = scorer._Recorder("unused")
    for when in (
        "setup",
        "call",
        "teardown",
    ):  # one over-long id reports three phases: one dropped case
        rec.pytest_runtest_logreport(R("x" * (scorer.MAX_NAME + 1), when))
    assert len(rec.dropped_ids) == 1


# --- Job Object setup failures must not leave a suspended pytest behind --------------------------


def _suspended_child_args(tmp_path):
    pidfile = tmp_path / "pid"
    code = f"import os,time;open({str(pidfile)!r},'w').write(str(os.getpid()));time.sleep(120)"
    return [sys.executable, "-c", code], pidfile


def _recording_popen(monkeypatch):
    procs = []
    real = subprocess.Popen

    def popen(*a, **kw):
        procs.append(real(*a, **kw))
        return procs[-1]

    monkeypatch.setattr(scorer.subprocess, "Popen", popen)
    return procs


@pytest.mark.skipif(os.name != "nt", reason="Job Objects")
@pytest.mark.parametrize("fail_at", ["assign", "resume"])
def test_job_setup_failure_terminates_the_owned_child_quickly(tmp_path, monkeypatch, fail_at):
    real_adopt = scorer._Job.adopt_and_resume

    def failing(self, proc):
        if fail_at == "resume":  # in the job, still suspended
            real_adopt_assign_only(self, proc)
        raise OSError(f"forced {fail_at} failure")

    def real_adopt_assign_only(self, proc):
        from ctypes import wintypes

        assert self.k32.AssignProcessToJobObject(self.handle, wintypes.HANDLE(int(proc._handle)))

    monkeypatch.setattr(scorer._Job, "adopt_and_resume", failing)
    procs = _recording_popen(monkeypatch)
    args, _ = _suspended_child_args(tmp_path)
    start = time.monotonic()
    with pytest.raises(OSError, match=f"forced {fail_at}"):
        scorer._run_pytest(args, str(tmp_path), dict(os.environ), 60)
    assert time.monotonic() - start < 20
    assert len(procs) == 1 and procs[0].poll() is not None  # the suspended child is gone
    assert real_adopt  # the real method stays untouched for other tests


@pytest.mark.skipif(os.name != "nt", reason="Job Objects")
def test_scorer_exits_3_quickly_when_job_assignment_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(
        scorer._Job, "adopt_and_resume", lambda self, proc: (_ for _ in ()).throw(OSError("forced"))
    )
    procs = _recording_popen(monkeypatch)
    suite = tmp_path / "repo"
    suite.mkdir()
    (suite / "test_a.py").write_text("def test_x(): pass")
    monkeypatch.setenv("PG_REPO", str(suite))
    monkeypatch.setenv("PG_CASES", str(tmp_path / "cases.json"))
    monkeypatch.setattr(sys, "argv", ["pg_pytest_score", "--timeout", "60"])
    start = time.monotonic()
    code = scorer.main()
    assert code == 3 and time.monotonic() - start < 20
    assert procs and all(p.poll() is not None for p in procs)
    assert not (tmp_path / "cases.json").exists()


@pytest.mark.skipif(os.name != "nt", reason="Job Objects")
def test_job_closes_its_handle_when_set_information_fails(monkeypatch):
    import ctypes

    closed = []
    real_windll = ctypes.WinDLL

    class Proxy:
        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            if name == "SetInformationJobObject":
                return lambda *a: 0
            if name == "CloseHandle":
                return lambda h: closed.append(h) or self.inner.CloseHandle(h)
            return getattr(self.inner, name)

    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: Proxy(real_windll(*a, **k)))
    with pytest.raises(OSError, match="SetInformationJobObject"):
        scorer._Job()
    assert len(closed) == 1


def test_dropped_tracking_is_bounded_and_reports_a_lower_bound(tmp_path):
    rec = scorer._Recorder(str(tmp_path / "r.json"))
    rec.out_bytes = scorer.OUT_CAP  # everything is over budget, so every id is dropped
    for i in range(scorer.DROP_TRACK + 50):
        rec._entry(f"t::{i}")
    assert len(rec.dropped_ids) == scorer.DROP_TRACK
