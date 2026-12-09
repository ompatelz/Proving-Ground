"""Trusted in-container runner: executes the task scorer and reports per-test outcomes.

This file is copied into the read-only trusted mount and run with the stdlib only. It is not
imported by the host. Per-test results travel over stdout as one marker line; code under test
runs in this same process and could forge the line, so results are evidence about cooperative
or buggy submissions, not a hostile-code guarantee.
"""

import importlib.util
import json
import os
import sys
import unittest

STATUS_ORDER = {"passed": 0, "skipped": 1, "failed": 2, "error": 3}


class Recorder(unittest.TestResult):
    def __init__(self) -> None:
        super().__init__()
        self.outcomes: dict[str, str] = {}

    def _record(self, test: unittest.TestCase, status: str) -> None:
        name = str(test.id())
        old = self.outcomes.get(name, "passed")
        if STATUS_ORDER[status] >= STATUS_ORDER[old] or name not in self.outcomes:
            self.outcomes[name] = status

    def addSuccess(self, test: unittest.TestCase) -> None:
        self._record(test, "passed")

    def addFailure(self, test: unittest.TestCase, err: object) -> None:
        self._record(test, "failed")

    def addError(self, test: unittest.TestCase, err: object) -> None:
        self._record(test, "error")

    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        self._record(test, "skipped")

    def addExpectedFailure(self, test: unittest.TestCase, err: object) -> None:
        self._record(test, "passed")

    def addUnexpectedSuccess(self, test: unittest.TestCase) -> None:
        self._record(test, "failed")

    def addSubTest(self, test: unittest.TestCase, subtest: unittest.TestCase, err: object) -> None:
        if err is not None:
            self._record(test, "failed")


def main() -> int:
    sys.path.insert(0, "/workspace")
    marker = os.environ["PG_MARKER"]
    real_stdout = sys.stdout
    sys.stdout = open(os.devnull, "w")  # noqa: SIM115 - test chatter must not reach the host
    spec = importlib.util.spec_from_file_location("pg_task_score", "/trusted/score.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    recorder = Recorder()
    try:
        spec.loader.exec_module(module)
        suite = unittest.defaultTestLoader.loadTestsFromModule(module)
        suite.run(recorder)
    except BaseException as exc:  # noqa: BLE001 - report any scorer-level crash as one error case
        recorder.outcomes["<scorer-crash>"] = "error"
        del exc
    cases = [{"name": name, "status": status} for name, status in sorted(recorder.outcomes.items())]
    sys.stdout = real_stdout
    print(marker + json.dumps(cases, separators=(",", ":")), flush=True)
    ok = bool(cases) and all(c["status"] == "passed" for c in cases)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
