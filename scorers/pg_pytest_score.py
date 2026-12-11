# ruff: noqa: E501
"""Trusted pytest scorer for image-bound tasks: runs the repository's tests and writes $PG_CASES.

Install it in the task image *outside* the repository (for example /opt/pg_pytest_score.py) and use it as
the task's scoring command:

    python /opt/pg_pytest_score.py [--timeout SECONDS] [--noconftest] [--plugins] [-- PYTEST_ARGS...]

The file plays two roles. Run as a script it is the supervisor: it starts pytest (in its own process
group) with this file loaded from its own path as a pytest plugin object, waits with a deadline, validates
what the plugin recorded and only then writes $PG_CASES (temporary file + os.replace). As a plugin it
records one result per pytest node id from the structured ``pytest_runtest_logreport`` /
``pytest_collectreport`` hooks, never from console output.

Case names are pytest node ids relative to $PG_REPO (``tests/test_calc.py::test_add``). Statuses:
passed, failed (the test body failed), error (setup/teardown error, duplicate node id), skipped
(skip, xfail and xpass all count as skipped: none of them is a pass).

Exit status 0 means "a trustworthy report was written" even when tests failed: the verdict is the
platform's job (every F2P and P2P case present and passed). Exit 3 means the report is untrusted and
**no PG_CASES file is written**: pytest killed by a signal, timed out, crashed or exited with a code
other than 0/1, collection errors, no tests collected, a missing, oversized (REPORT_CAP), malformed,
duplicate-key, too-deep or wrongly typed plugin report, an unknown status, a plugin exit status that
differs from the real process exit code, duplicate node ids, or cases that were dropped because there
were more than MAX_CASES or their PG_CASES encoding would exceed OUT_CAP (the bound runner's own
limits, applied while collecting, when reading the report and to the final bytes). Exit 2 is a usage
error (Python older than 3.11, unknown option, bad --timeout: a plain number of seconds in (0, 3600]); pytest is not started.
Required cases that never ran are simply absent from the report and are never counted as passed.

Processes: pytest and everything it started are removed however the run ends (normal exit, timeout,
exception, SIGTERM/Ctrl-C). POSIX: one killpg of pytest's own process group, which also removes
background children left by tests. Windows: pytest is created suspended, put into a Job Object and then
resumed; terminating the job removes exactly that set, orphans included, and KILL_ON_JOB_CLOSE does the
same if the supervisor itself dies. If the job cannot be set up the run fails closed (exit 3). Nothing is
ever found or killed by process name. The bound runner is Linux; Windows is supported for development.

Environment: PYTEST_ADDOPTS and PYTEST_PLUGINS are dropped, installed third-party plugins are not
autoloaded (``--plugins`` opts in), the empty scorer-owned ini replaces repository ini files, and the
reporter is loaded from this file's path (a repository file with the same name cannot stand in for it).
The launcher removes the repository (the working directory) from sys.path before any trusted import, on
every Python version, and only then puts it first, so a repository json.py or pytest.py cannot shadow
the supervisor's or pytest's own imports.

Trust model: the repository's own code runs in the same process as pytest, so a hostile repository can
tamper with the framework; this scorer is for cooperative or merely buggy submissions, like the rest of
the bound runner. Pin ``conftest.py`` through the task's ``test_files`` if the submission is allowed to
write files that pytest would import.
"""

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time

MAX_CASES = 20_000
DROP_TRACK = 10_000  # most dropped ids remembered for the diagnostic count (then a lower bound)
MAX_NAME = 1000
MAX_ERRORS = 20  # collection-error messages kept (the count is kept separately)
OUT_CAP = 4_000_000  # the bound runner discards a larger PG_CASES (and more than MAX_CASES cases)
REPORT_CAP = 8_000_000  # bytes of plugin report read before any JSON parsing
MAX_TIMEOUT = 3600.0
STATUSES = ("passed", "failed", "error", "skipped")
CASE_OVERHEAD = 36  # bytes around a name in PG_CASES: {"name":"...","status":"passed"},


def _cost(name):
    """Exact bytes this case occupies in PG_CASES (JSON-escaped, UTF-8), plus a comma."""
    return len(json.dumps(name, ensure_ascii=False).encode("utf-8", "replace")) + CASE_OVERHEAD


TAIL_BYTES = 3000  # of pytest's own output echoed for diagnosis; the runner keeps only 6 KB anyway
REPORT_ENV = "PG_PYTEST_REPORT"


# --- plugin half: runs inside pytest -------------------------------------------------------------


class _Recorder:
    """Keeps at most MAX_CASES node ids of at most MAX_NAME characters whose PG_CASES encoding fits OUT_CAP.
    Anything beyond that is only counted (``dropped``), never recorded, and makes the report untrusted."""

    def __init__(self, path):
        self.path = path
        self.results = {}  # nodeid -> {"setup": outcome, "call": outcome, "teardown": outcome, "skip": bool}
        self.out_bytes = 2
        # Hashes of distinct dropped node ids (so phases are not counted as cases), bounded at DROP_TRACK:
        # once full, ``dropped`` is a lower bound.
        self.dropped_ids = set()
        self.duplicates = set()
        self.collection_errors = []
        self.collection_error_count = 0

    def _entry(self, nodeid):
        entry = self.results.get(nodeid)
        if entry is not None:
            return entry
        size = _cost(nodeid)
        if (
            len(nodeid) > MAX_NAME
            or len(self.results) >= MAX_CASES
            or self.out_bytes + size > OUT_CAP
        ):
            if len(self.dropped_ids) < DROP_TRACK:
                self.dropped_ids.add(hash(nodeid))
            return None
        self.out_bytes += size
        entry = self.results[nodeid] = {}
        return entry

    def pytest_collectreport(self, report):
        if report.failed:
            self.collection_error_count += 1
            if len(self.collection_errors) < MAX_ERRORS:
                lines = str(report.longrepr).strip().splitlines() or [""]
                self.collection_errors.append(f"{str(report.nodeid)[:200]} ({lines[-1][:200]})")

    def pytest_runtest_logreport(self, report):
        entry = self._entry(report.nodeid)
        if entry is None:
            return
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
            "collection_error_count": self.collection_error_count,
            "dropped": len(self.dropped_ids),
        }
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, separators=(",", ":"))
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


def _kill_group(proc):
    """POSIX: pytest leads its own process group, so one killpg removes every descendant (even after pytest
    itself exited, and background children a test left behind), and only those."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


class _Job:
    """Windows: a Job Object owns pytest and every process it starts, whether they are still its children
    or orphaned. Terminating (or just closing) the job removes exactly that set; nothing is found by name.
    pytest is created suspended, put in the job, then resumed, so it cannot start a child first."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32 = self.k32
        for name, res, args in (
            ("CreateJobObjectW", wintypes.HANDLE, [wintypes.LPVOID, wintypes.LPCWSTR]),
            (
                "SetInformationJobObject",
                wintypes.BOOL,
                [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD],
            ),
            ("AssignProcessToJobObject", wintypes.BOOL, [wintypes.HANDLE, wintypes.HANDLE]),
            ("TerminateJobObject", wintypes.BOOL, [wintypes.HANDLE, wintypes.UINT]),
            ("CloseHandle", wintypes.BOOL, [wintypes.HANDLE]),
        ):
            fn = getattr(k32, name)
            fn.restype, fn.argtypes = res, args

        class Basic(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
            ]  # fmt: skip

        class Extended(ctypes.Structure):
            _fields_ = [
                ("Basic", Basic), ("IoInfo", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]  # fmt: skip

        self.handle = k32.CreateJobObjectW(None, None)
        if not self.handle:
            raise OSError(f"CreateJobObject failed ({ctypes.get_last_error()})")
        info = Extended()
        info.Basic.LimitFlags = (
            0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: also if the supervisor itself dies
        )
        if not k32.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            k32.CloseHandle(self.handle)
            self.handle = None
            raise OSError(f"SetInformationJobObject failed ({ctypes.get_last_error()})")

    def adopt_and_resume(self, proc):
        import ctypes
        from ctypes import wintypes

        handle = wintypes.HANDLE(int(proc._handle))  # noqa: SLF001 - the process handle Popen already owns
        if not self.k32.AssignProcessToJobObject(self.handle, handle):
            raise OSError(f"AssignProcessToJobObject failed ({ctypes.get_last_error()})")
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
        if ntdll.NtResumeProcess(handle) != 0:
            raise OSError("NtResumeProcess failed")

    def close(self):
        if self.handle:
            self.k32.TerminateJobObject(self.handle, 1)
            self.k32.CloseHandle(self.handle)
            self.handle = None


def _run_pytest(args, cwd, env, timeout):
    """(returncode or None on timeout, output tail). A reader thread drains the pipe so a chatty test
    cannot block, and only the last TAIL_BYTES are kept. However this ends (normal exit, timeout, an
    exception, SIGTERM or Ctrl-C turned into SystemExit/KeyboardInterrupt), pytest and its whole process
    tree are removed: a process group on POSIX, a Job Object on Windows."""
    posix = os.name == "posix"
    job = None if posix else _Job()
    proc = None
    try:
        proc = subprocess.Popen(
            args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, start_new_session=posix,
            creationflags=0 if posix else 0x00000004,  # CREATE_SUSPENDED
        )  # fmt: skip
        if job:
            job.adopt_and_resume(proc)
        tail = [b""]

        def drain():
            for chunk in iter(lambda: proc.stdout.read(65536), b""):
                tail[0] = (tail[0] + chunk)[-TAIL_BYTES:]

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        timed_out = False
        if posix and hasattr(os, "waitid"):
            # Wait without reaping, so the pid (our process-group id) cannot be reused before the cleanup below.
            deadline = time.monotonic() + timeout
            while True:
                done = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
                if done is not None and done.si_pid:
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                time.sleep(0.05)
        else:
            try:
                proc.wait(timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
    finally:
        if proc is not None:
            if job:
                job.close()
            elif posix:
                _kill_group(proc)
            # Also the exact owned Popen: if adopt/resume failed it was never in the job (and is still suspended).
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(30)
            except subprocess.TimeoutExpired:
                pass  # shortcut: kill was issued; do not hang the scorer on an unkillable process
        elif job:
            job.close()
    reader.join(5)  # a grandchild that kept the pipe open must not hang the scorer
    return (None if timed_out else proc.returncode), tail[0].decode("utf-8", "replace")


def _no_duplicate_keys(pairs):
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key in report")
    return dict(pairs)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _validate(data):
    """Why ``data`` is not a well-formed plugin report, or None. Independent of the plugin's own code."""
    keys = {
        "complete",
        "exitstatus",
        "cases",
        "duplicates",
        "collection_errors",
        "collection_error_count",
        "dropped",
    }
    if not isinstance(data, dict) or set(data) != keys:
        return "report has the wrong shape"
    if data["complete"] is not True or not _is_int(data["exitstatus"]):
        return "report is not marked complete or has a bad exit status"
    cases = data["cases"]
    if not isinstance(cases, dict) or len(cases) > MAX_CASES:
        return f"report cases are not an object of at most {MAX_CASES} entries"
    total = 2
    for name, status in cases.items():
        if not isinstance(name, str) or not name or len(name) > MAX_NAME or status not in STATUSES:
            return "report has a bad case name or status"
        total += _cost(name)
    if total > OUT_CAP:
        return "report cases would not fit the runner's PG_CASES size cap"
    dups = data["duplicates"]
    if not isinstance(dups, list) or any(not isinstance(d, str) or d not in cases for d in dups):
        return "report duplicates are malformed"
    errors = data["collection_errors"]
    if (
        not isinstance(errors, list)
        or len(errors) > MAX_ERRORS
        or any(not isinstance(e, str) or len(e) > 500 for e in errors)
    ):
        return "report collection errors are malformed"
    for key in ("collection_error_count", "dropped"):
        if not _is_int(data[key]) or data[key] < 0:
            return f"report {key} is malformed"
    if data["collection_error_count"] < len(errors):
        return "report collection error count is inconsistent"
    return None


def _load_report(path):
    """(report, None) or (None, why). The file is untrusted: bounded read first, strict parse, then schema."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read(REPORT_CAP + 1)
    except OSError:
        return None, "no complete report from the pytest plugin (crash before session finish)"
    if len(raw) > REPORT_CAP:
        return None, f"plugin report larger than {REPORT_CAP} bytes"
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except (ValueError, RecursionError) as err:  # UnicodeDecodeError is a ValueError
        return None, f"plugin report is not valid JSON ({type(err).__name__})"
    why = _validate(data)
    return (None, why) if why else (data, None)


# The reporter is loaded from this file's own path (never by module name, so a repository file called
# pg_pytest_score.py cannot stand in for it) and registered as a plugin object. The working directory (the
# repository) is removed from sys.path first, on every Python version, so a repository json.py or pytest.py
# cannot shadow what the trusted code imports; only afterwards is the repository put first on sys.path, as
# it would be for `python -m pytest` run from the repository.
_BOOTSTRAP = """
import os, sys
here = os.path.realpath(os.getcwd())  # the repository: never importable while the trusted code loads
sys.path[:] = [p for p in sys.path if p and os.path.realpath(p) != here]
import importlib.util
spec = importlib.util.spec_from_file_location("_pg_pytest_reporter", sys.argv[1])
reporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reporter)
import pytest
sys.path.insert(0, sys.argv[2])
sys.exit(pytest.main(sys.argv[3:], plugins=[reporter]))
"""


def _parse_timeout(text):
    """Seconds as a plain decimal in (0, MAX_TIMEOUT], else None: no 'true', nan, inf, 1e9, signs or ''."""
    if not text or not re.fullmatch(r"\d+(\.\d+)?", text):
        return None
    value = float(text)
    return value if 0 < value <= MAX_TIMEOUT else None


def _usage(message):
    print(f"pg_pytest_score: {message}", file=sys.stderr)
    return 2


def supervise(argv, env=None):
    if sys.version_info < (3, 11):  # noqa: UP036 - shipped into images with unknown Pythons
        return _usage(
            "Python 3.11 or newer is required (the trusted import isolation relies on it)"
        )
    env = dict(os.environ if env is None else env)
    repo = env.get("PG_REPO") or os.getcwd()
    cases_path = env.get("PG_CASES")
    if not cases_path:
        return _usage("PG_CASES is not set")
    timeout, noconftest, plugins, extra = 600.0, False, False, []
    args = list(argv)
    while args:
        arg = args.pop(0)
        if arg == "--timeout":
            timeout = _parse_timeout(args.pop(0) if args else "")
            if timeout is None:
                return _usage(
                    f"--timeout needs a plain number of seconds above 0 and at most {MAX_TIMEOUT:g}"
                )
        elif arg == "--noconftest":
            noconftest = True
        elif arg == "--plugins":
            plugins = True
        elif arg == "--":
            extra = args
            break
        else:
            return _usage(f"unknown option {arg!r}")

    with tempfile.TemporaryDirectory(prefix="pg_pytest_") as scratch:
        report_path = os.path.join(scratch, "report.json")
        empty_ini = os.path.join(scratch, "pytest.ini")
        open(empty_ini, "w").close()
        # Deterministic environment: ambient pytest options/plugins cannot reshape the run, and with
        # PYTHONSAFEPATH (Python 3.11+) the repository is not on sys.path while the trusted code imports.
        for name in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
            env.pop(name, None)
        env[REPORT_ENV] = report_path
        env["PYTHONSAFEPATH"] = "1"
        if plugins:
            env.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD", None)
        else:
            env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = (
                "1"  # installed third-party plugins cannot reshape the report
            )
        command = [
            sys.executable, "-c", _BOOTSTRAP, os.path.abspath(__file__), os.path.abspath(repo),
            "-c", empty_ini, "--rootdir", repo, "--confcutdir", repo, "-p", "no:cacheprovider", "-q", "--no-header", "-rN",
        ]  # fmt: skip
        if noconftest:
            command.append("--noconftest")
        command += extra or ["."]
        code, tail = _run_pytest(command, repo, env, timeout)
        report, why = _load_report(report_path)
        scratch_survived = os.path.isdir(scratch)

    problems = []
    if not scratch_survived:
        problems.append(
            "the scorer's scratch directory vanished while pytest ran (removed by another process)"
        )
    if code is None:
        problems.append(f"pytest timed out after {timeout:g}s and was killed")
    elif code < 0:
        problems.append(f"pytest was killed by signal {-code}")
    elif code not in (0, 1):
        problems.append(f"pytest exited with code {code} ({_EXIT_MEANING.get(code, 'unexpected')})")
    cases = []
    write = False
    if report is None:
        problems.append(why)
    else:
        write = True
        statuses = report["cases"]
        if report["collection_error_count"]:
            shown = ", ".join(report["collection_errors"][:10])
            problems.append(f"collection errors ({report['collection_error_count']}): {shown}")
        duplicates = set(report["duplicates"])
        if duplicates:
            problems.append("duplicate test ids: {}".format(", ".join(sorted(duplicates)[:10])))
        if report["dropped"]:
            problems.append(
                f"{'at least ' if report['dropped'] >= DROP_TRACK else ''}{report['dropped']} cases were dropped (too many, too long or over the size budget)"
            )
        if not statuses:
            problems.append("no tests were collected")
        for name, status in statuses.items():
            cases.append({"name": name, "status": "error" if name in duplicates else status})
        bad = any(c["status"] in ("failed", "error") for c in cases)
        if code is not None and code >= 0 and report["exitstatus"] != code:
            problems.append(
                f"plugin recorded pytest exit status {report['exitstatus']} but the process exited {code}"
            )
        if code == 0 and bad:
            problems.append("report has failing cases but pytest exited 0")
        if code == 1 and not bad and not report["collection_error_count"]:
            problems.append("pytest exited 1 but the report has no failing case")
        payload = json.dumps(cases, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(payload) > OUT_CAP or len(cases) > MAX_CASES:
            problems.append(
                f"case report would be {len(payload)} bytes / {len(cases)} cases, over the runner's cap"
            )
    if (
        write and not problems
    ):  # an untrusted run leaves no PG_CASES behind, only the diagnostics below
        tmp = cases_path + ".tmp"
        with open(tmp, "wb") as handle:
            handle.write(payload)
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


def _terminate(signum, frame):
    raise SystemExit(128 + signum)  # unwinds through the cleanup in _run_pytest


def main():
    for name in ("SIGTERM", "SIGINT", "SIGBREAK", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _terminate)
    try:
        return supervise(sys.argv[1:])
    except Exception as err:  # noqa: BLE001 - a clean untrusted exit, never a bare traceback
        print(
            f"pg_pytest_score: UNTRUSTED REPORT: scorer failure: {type(err).__name__}: {str(err)[:300]}",
            file=sys.stderr,
        )
        return 3


if __name__ == "__main__":
    sys.exit(main())
