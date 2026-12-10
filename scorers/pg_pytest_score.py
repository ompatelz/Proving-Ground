# ruff: noqa: E501
"""Trusted pytest scorer for image-bound tasks: runs the repository's tests and writes $PG_CASES.

Install it in the task image *outside* the repository (for example /opt/pg_pytest_score.py) and use it as
the task's scoring command:

    python /opt/pg_pytest_score.py [--timeout SECONDS] [--noconftest] [--plugins] [-- PYTEST_ARGS...]

The file plays two roles. Run as a script it is the supervisor: it starts pytest in its own process
group with this same file loaded as a pytest plugin, waits with a deadline, validates what the plugin
recorded and only then writes $PG_CASES (temporary file + os.replace, so a partial report is never read).
Loaded with ``-p`` it is the plugin: it records one result per pytest node id from the structured
``pytest_runtest_logreport`` / ``pytest_collectreport`` hooks, never from console output.

Case names are pytest node ids relative to $PG_REPO (``tests/test_calc.py::test_add``). Statuses:
passed, failed (the test body failed), error (setup/teardown error, duplicate node id), skipped
(skip, xfail and xpass all count as skipped: none of them is a pass).

Exit status 0 means "a trustworthy report was written" even when tests failed: the verdict is the
platform's job (every F2P and P2P case present and passed). Anything that makes the report untrustworthy
exits nonzero (and the report is still written when one exists, for diagnosis): pytest killed by a
signal, timed out, crashed or exited with a code other than 0/1, collection errors, no tests collected,
missing or incomplete plugin report, a plugin report that disagrees with pytest's exit code,
duplicate node ids, or more than MAX_CASES cases. Required cases that never ran are simply absent from
the report and are therefore never counted as passed.

Trust model: the repository's own code runs in the same process as pytest, so a hostile repository can
tamper with the framework; this scorer is for cooperative or merely buggy submissions, like the rest of
the bound runner. It does protect against the cheap accidents: it ignores repository ini files and
``addopts`` (it uses its own empty config), does not autoload installed third-party pytest plugins
(``--plugins`` re-enables them, for example pytest-asyncio), disables the cache plugin, and rejects reports whose
counts contradict pytest's exit code. Pin ``conftest.py`` through the task's ``test_files`` if the
submission is allowed to write files that pytest would import.
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading

MAX_CASES = 20_000  # the bound runner discards larger reports
MAX_NAME = 1000
TAIL_BYTES = 3000  # of pytest's own output echoed for diagnosis; the runner keeps only 6 KB anyway
REPORT_ENV = "PG_PYTEST_REPORT"


# --- plugin half: runs inside pytest -------------------------------------------------------------


class _Recorder:
    def __init__(self, path):
        self.path = path
        self.results = {}  # nodeid -> {"setup": outcome, "call": outcome, "teardown": outcome, "skip": bool}
        self.duplicates = set()
        self.collection_errors = []

    def pytest_collectreport(self, report):
        if report.failed:
            lines = str(report.longrepr).strip().splitlines() or [""]
            self.collection_errors.append(f"{str(report.nodeid)[:MAX_NAME]} ({lines[-1][:200]})")

    def pytest_runtest_logreport(self, report):
        entry = self.results.setdefault(report.nodeid, {})
        if report.when in entry:
            self.duplicates.add(report.nodeid)
        entry[report.when] = report.outcome
        if report.skipped or hasattr(report, "wasxfail"):
            entry["skip"] = True

    def pytest_sessionfinish(self, session, exitstatus):
        report = {
            "complete": True,
            "exitstatus": int(exitstatus),
            "cases": {nodeid: _status(entry) for nodeid, entry in self.results.items()},
            "duplicates": sorted(self.duplicates),
            "collection_errors": self.collection_errors,
        }
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(report, handle)
        os.replace(tmp, self.path)


def _status(entry):
    if entry.get("skip"):
        return "skipped"
    if entry.get("call") == "failed":
        return "failed"
    if "failed" in (entry.get("setup"), entry.get("teardown")):
        return "error"
    if (
        entry.get("setup") == "passed"
        and entry.get("call") == "passed"
        and entry.get("teardown") == "passed"
    ):
        return "passed"
    return "error"  # an unfinished test (for example a crash between phases) is never a pass


def pytest_configure(config):
    path = os.environ.get(REPORT_ENV)
    if path:
        config.pluginmanager.register(_Recorder(path), "pg-recorder")


# --- supervisor half: runs outside pytest --------------------------------------------------------


def _run_pytest(args, cwd, env, timeout):
    """(returncode or None on timeout, output tail). A reader thread drains the pipe so a chatty test
    cannot block, and only the last TAIL_BYTES are kept."""
    posix = os.name == "posix"
    proc = subprocess.Popen(
        args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, start_new_session=posix,
    )  # fmt: skip
    tail = [b""]

    def drain():
        for chunk in iter(lambda: proc.stdout.read(65536), b""):
            tail[0] = (tail[0] + chunk)[-TAIL_BYTES:]

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        if posix:
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # pytest and anything it started
            except ProcessLookupError:
                pass
        else:
            proc.kill()
        proc.wait()
    reader.join(5)  # a grandchild that kept the pipe open must not hang the scorer
    return (None if timed_out else proc.returncode), tail[0].decode("utf-8", "replace")


def _load_report(path):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("complete") is not True:
        return None
    return data


def supervise(argv, env=None):
    env = dict(os.environ if env is None else env)
    repo = env.get("PG_REPO") or os.getcwd()
    cases_path = env.get("PG_CASES")
    if not cases_path:
        print("pg_pytest_score: PG_CASES is not set", file=sys.stderr)
        return 2
    timeout, noconftest, plugins, extra = 600.0, False, False, []
    args = list(argv)
    while args:
        arg = args.pop(0)
        if arg == "--timeout":
            timeout = float(args.pop(0))
        elif arg == "--noconftest":
            noconftest = True
        elif arg == "--plugins":
            plugins = True
        elif arg == "--":
            extra = args
            break
        else:
            print(f"pg_pytest_score: unknown option {arg!r}", file=sys.stderr)
            return 2

    with tempfile.TemporaryDirectory(prefix="pg_pytest_") as scratch:
        report_path = os.path.join(scratch, "report.json")
        empty_ini = os.path.join(scratch, "pytest.ini")
        open(empty_ini, "w").close()
        here = os.path.dirname(os.path.abspath(__file__))
        env[REPORT_ENV] = report_path
        env["PYTHONPATH"] = here + os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else here
        if not plugins:
            env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = (
                "1"  # installed third-party plugins cannot reshape the report
            )
        command = [
            sys.executable, "-m", "pytest", "-c", empty_ini, "--rootdir", repo,
            "-p", os.path.splitext(os.path.basename(__file__))[0], "-p", "no:cacheprovider",
            "-q", "--no-header", "-rN",
        ]  # fmt: skip
        if noconftest:
            command.append("--noconftest")
        command += extra or ["."]
        code, tail = _run_pytest(command, repo, env, timeout)
        report = _load_report(report_path)

    problems = []
    if code is None:
        problems.append(f"pytest timed out after {timeout}s and was killed")
    elif code < 0:
        problems.append(f"pytest was killed by signal {-code}")
    elif code not in (0, 1):
        problems.append(f"pytest exited with code {code} ({_EXIT_MEANING.get(code, 'unexpected')})")
    cases = []
    if report is None:
        problems.append("no complete report from the pytest plugin (crash before session finish)")
    else:
        statuses = report["cases"]
        if len(statuses) > MAX_CASES:
            problems.append(f"more than {MAX_CASES} cases")
            statuses = {}
        if report["collection_errors"]:
            problems.append(
                "collection errors: {}".format(", ".join(report["collection_errors"][:10]))
            )
        duplicates = set(report["duplicates"])
        if duplicates:
            problems.append("duplicate test ids: {}".format(", ".join(sorted(duplicates)[:10])))
        if not statuses:
            problems.append("no tests were collected")
        too_long = [name for name in statuses if len(name) > MAX_NAME]
        if too_long:
            problems.append(f"{len(too_long)} test ids longer than {MAX_NAME} characters")
        for name, status in statuses.items():
            if len(name) <= MAX_NAME:
                cases.append({"name": name, "status": "error" if name in duplicates else status})
        bad = any(c["status"] in ("failed", "error") for c in cases)
        if code == 0 and bad:
            problems.append("report has failing cases but pytest exited 0")
        if code == 1 and not bad and not report["collection_errors"]:
            problems.append("pytest exited 1 but the report has no failing case")

    if report is not None:
        tmp = cases_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(cases, handle)
        os.replace(tmp, cases_path)  # atomic: the runner never sees a half-written report
    counts = {}
    for case in cases:
        counts[case["status"]] = counts.get(case["status"], 0) + 1
    # Order matters: the bound runner keeps only the end of the output, so pytest's tail comes first,
    # then the reasons, then the one-line summary.
    if problems:
        print(tail[-TAIL_BYTES:], file=sys.stderr)
        for problem in problems:
            print(f"pg_pytest_score: UNTRUSTED REPORT: {problem}", file=sys.stderr)
        sys.stderr.flush()
    print(f"pg_pytest_score: {len(cases)} cases {json.dumps(counts, sort_keys=True)}", flush=True)
    return 3 if problems else 0


_EXIT_MEANING = {2: "interrupted", 3: "internal error", 4: "usage error", 5: "no tests collected"}

if __name__ == "__main__":
    sys.exit(supervise(sys.argv[1:]))
