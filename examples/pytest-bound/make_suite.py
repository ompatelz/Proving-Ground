"""Print the pg-custom-suite/1 document for the pytest-bound example.

    python examples/pytest-bound/make_suite.py IMAGE_REF > suite.json

IMAGE_REF is the local image pinned by digest, e.g. pg-pytest-bound@sha256:<id>. Synthetic example:
the repository, tests and gold patch are authored here, not taken from any public benchmark.
"""

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE_COMMIT = "c" * 40
COMMAND = "python /opt/pg_pytest_score.py --timeout 120 -- tests"
FAIL_TO_PASS = ["tests/test_calc.py::test_add", "tests/test_calc.py::test_add_negative"]
PASS_TO_PASS = [
    "tests/test_calc.py::test_mul",
    "tests/test_util.py::test_neg",
    "tests/test_util.py::test_clamp[0-0]",
    "tests/test_util.py::test_clamp[5-5]",
    "tests/test_util.py::test_clamp[99-10]",
    "tests/test_util.py::TestScale::test_double",
]


def build(image, task_count=2):
    tasks = [
        {
            "task_id": f"pytest-calc-{i}",
            "repo": "example/pytest-bound",
            "base_commit": BASE_COMMIT,
            "issue_text": "add() subtracts instead of adding",
            "environment": {"image": image, "setup_steps": []},
            "scoring": {
                "command": COMMAND,
                "fail_to_pass": FAIL_TO_PASS,
                "pass_to_pass": PASS_TO_PASS,
                "test_files": {
                    "tests/test_calc.py": (HERE / "hidden" / "test_calc.py").read_text()
                },
            },
            "tags": ["bound", "pytest"],
            "gold_patch": (HERE / "gold.patch").read_text(),
        }
        for i in range(task_count)
    ]
    return {"schema": "pg-custom-suite/1", "tasks": tasks}


if __name__ == "__main__":
    print(json.dumps(build(sys.argv[1]), indent=1))
