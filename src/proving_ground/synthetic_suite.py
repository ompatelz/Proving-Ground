"""Synthetic multi-task suite for harness validation. NOT a benchmark: results say nothing about
real coding-agent ability. Gold patches here exist only so mock agents can replay them."""

import json
from typing import Any

from proving_ground.agent_runtime.run import build_prompt
from proving_ground.contracts import Task
from proving_ground.manifests import dump_task
from proving_ground.proxy import cassette_key

PRICING_NOTE = "synthetic"
# task_id -> (buggy stub, gold, scorer, issue)
_SPECS: dict[str, tuple[str, str, str, str]] = {
    "syn-add": (
        "def add(a, b):\n    return a - b\n",
        "def add(a, b):\n    return a + b\n",
        "import unittest\nfrom solution import add\n\nclass T(unittest.TestCase):\n"
        "    def test_f2p(self):\n        self.assertEqual(add(2, 3), 5)\n        self.assertEqual(add(-4, 1), -3)\n"
        "    def test_p2p(self):\n        self.assertEqual(add(0, 0), 0)\n",
        "add() subtracts instead of adding.",
    ),
    "syn-reverse": (
        "def rev(s):\n    return s\n",
        "def rev(s):\n    return s[::-1]\n",
        "import unittest\nfrom solution import rev\n\nclass T(unittest.TestCase):\n"
        "    def test_f2p(self):\n        self.assertEqual(rev('abc'), 'cba')\n"
        "    def test_p2p(self):\n        self.assertEqual(rev(''), '')\n",
        "rev() returns its input unchanged; it must reverse the string.",
    ),
    "syn-even": (
        "def is_even(n):\n    return n % 2 == 1\n",
        "def is_even(n):\n    return n % 2 == 0\n",
        "import unittest\nfrom solution import is_even\n\nclass T(unittest.TestCase):\n"
        "    def test_f2p(self):\n        self.assertTrue(is_even(4))\n        self.assertFalse(is_even(7))\n",
        "is_even() has its parity check inverted.",
    ),
    "syn-clamp": (
        "def clamp(x, lo, hi):\n    return x\n",
        "def clamp(x, lo, hi):\n    return max(lo, min(x, hi))\n",
        "import unittest\nfrom solution import clamp\n\nclass T(unittest.TestCase):\n"
        "    def test_f2p(self):\n        self.assertEqual(clamp(9, 0, 5), 5)\n        self.assertEqual(clamp(-1, 0, 5), 0)\n"
        "    def test_p2p(self):\n        self.assertEqual(clamp(3, 0, 5), 3)\n",
        "clamp() never limits its argument to [lo, hi].",
    ),
}
TASK_IDS = tuple(_SPECS)
MODEL = "mock-model"


def tasks(version: str = "synthetic-v1") -> list[Task]:
    return [
        Task(
            task_id=i,
            suite_version=version,
            files=(("solution.py", stub),),
            writable_paths=("solution.py",),
            scorer=scorer,
            issue=issue,
        )
        for i, (stub, _, scorer, issue) in _SPECS.items()
    ]


def import_body(
    suite_id: str = "synthetic", version: str = "synthetic-v1", controls_policy: str = "waived"
) -> dict[str, Any]:
    """``waived`` (the fixture default) cannot yield verified controls; pass ``"required"`` to carry
    the gold replacements the server needs to run the trusted gold/empty controls itself."""
    controls = {"controls": {"gold": gold_patches()}} if controls_policy == "required" else {}
    return controls | {
        "controls_policy": controls_policy,
        "suite_id": suite_id,
        "version": version,
        "tasks": [json.loads(dump_task(t)) for t in tasks(version)],
        "source": {
            "kind": "synthetic",
            "name": "proving-ground synthetic harness suite",
            "acquired_on": "generated",
            "terms_review": "not applicable: original synthetic code",
            "selection": "all tasks",
            "exclusions": "none",
        },
    }


def gold_patches() -> dict[str, list[list[str]]]:
    return {i: [["solution.py", gold]] for i, (_, gold, _, _) in _SPECS.items()}


def run_trusted_controls(
    http: Any, suite_id: str = "synthetic", version: str = "synthetic-v1", timeout_s: float = 300
) -> dict[str, Any]:
    """Run the server-side gold/empty controls through the API (an httpx.Client with the write
    token) and record them. Returns the controls state; raises if they do not verify in time."""
    import time

    started = http.post(f"/v1/suites/{suite_id}/controls/run", params={"version": version})
    started.raise_for_status()
    ids = started.json()
    deadline = time.monotonic() + timeout_s
    while any(
        http.get(f"/v1/runs/{ids[k]}").json()["status"] not in ("completed", "failed", "cancelled")
        for k in ("gold_run_id", "empty_run_id")
    ):
        if time.monotonic() > deadline:
            raise TimeoutError("control runs did not finish (is a worker running?)")
        time.sleep(1)
    rec = http.post(
        "/v1/suites/controls",
        json={
            "suite_id": suite_id,
            "version": version,
            "gold_run_id": ids["gold_run_id"],
            "empty_run_id": ids["empty_run_id"],
        },
    )
    rec.raise_for_status()
    state: dict[str, Any] = rec.json()
    if not state["controls_verified"]:
        raise RuntimeError(f"controls did not verify: {state}")
    return state


def naive_cassette(solved: set[str], version: str = "synthetic-v1") -> dict[str, Any]:
    """Replay entries for the naive adapter: correct rewrite for ``solved`` tasks, wrong otherwise."""
    entries = {}
    for task in tasks(version):
        prompt = build_prompt(
            {
                "task_id": task.task_id,
                "issue": task.issue,
                "files": dict(task.files),
                "writable_paths": list(task.writable_paths),
            }
        )
        body = _SPECS[task.task_id][1] if task.task_id in solved else "def wrong():\n    pass\n"
        entries[cassette_key(MODEL, [{"role": "user", "content": prompt}])] = {
            "content": f'<file path="solution.py">\n{body}</file>',
            "prompt_tokens": len(prompt) // 4 + 1,
            "completion_tokens": len(body) // 4 + 1,
        }
    return {
        "schema": 1,
        "synthetic": True,
        "default": {"content": "pong", "prompt_tokens": 5, "completion_tokens": 2},
        "entries": entries,
    }
