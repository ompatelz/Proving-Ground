"""Tiny SYNTHETIC fixtures shaped like SWE-bench rows. Not benchmark data."""

import copy
import json
from typing import Any

from proving_ground.importers import SourceInfo, TaskLimits, TermsReview

LIMITS = TaskLimits(
    timeout_s=600, cpu_count=2, memory_mb=4096, pids=256, max_cost_usd=1.0, max_tokens=200_000
)
TERMS = TermsReview("reviewed_permitted", "synthetic test fixture", "tester", "2026-12-09")
SOURCE = SourceInfo("synthetic-swebench-shaped", "rev-0001", "2026-12-09", TERMS)
DIFF = (
    "diff --git a/src/mod.py b/src/mod.py\n--- a/src/mod.py\n+++ b/src/mod.py\n"
    "@@ -1 +1 @@\n-a\n+b\n"
)
TEST_DIFF = (
    "diff --git a/tests/test_mod.py b/tests/test_mod.py\n--- a/tests/test_mod.py\n"
    "+++ b/tests/test_mod.py\n@@ -1 +1 @@\n-a\n+b\n"
)


def rec(i: int = 1, **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "repo": "example/synthetic-lib",
        "instance_id": f"example__synthetic-lib-{i}",
        "base_commit": f"{i:040x}",
        "patch": DIFF,
        "test_patch": TEST_DIFF,
        "problem_statement": f"Synthetic issue {i}",
        "hints_text": "",
        "created_at": "2023-01-02T03:04:05Z",
        "version": "1.0",
        "FAIL_TO_PASS": json.dumps([f"tests/test_mod.py::test_fix_{i}"]),
        "PASS_TO_PASS": json.dumps(["tests/test_mod.py::test_keep"]),
        "environment_setup_commit": f"{i + 100:040x}",
    }
    return {**copy.deepcopy(base), **over}


def blob(records: list[dict[str, Any]]) -> bytes:
    return json.dumps(records).encode()


def jsonl(records: list[dict[str, Any]]) -> bytes:
    return ("\n".join(json.dumps(r) for r in records) + "\n").encode()


def custom_task(i: int = 1, **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "task_id": f"custom-{i}",
        "repo": "example/custom-app",
        "base_commit": f"{i:040x}",
        "issue_text": f"Fix custom bug {i}",
        "tags": ["unit"],
        "environment": {
            "image": "example/py@sha256:" + "a" * 64,
            "setup_steps": ["pip install -e ."],
        },
        "scoring": {
            "command": "python -m pytest -q",
            "fail_to_pass": ["t::a"],
            "pass_to_pass": ["t::b"],
            "test_files": {"tests/test_a.py": "def test_a(): ..."},
        },
        "gold_patch": DIFF,
    }
    return {**copy.deepcopy(base), **over}


def custom_blob(tasks: list[dict[str, Any]]) -> bytes:
    return json.dumps({"schema": "pg-custom-suite/1", "tasks": tasks}).encode()
