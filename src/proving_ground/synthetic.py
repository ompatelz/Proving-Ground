"""Trusted controls: no LLM calls or public benchmark claims."""

from proving_ground.contracts import Submission, Task

SCORER = """import unittest
from solution import add

class Checks(unittest.TestCase):
    def test_fail_to_pass(self):
        self.assertEqual(add(2, 3), 5)
        self.assertEqual(add(-4, 1), -3)

    def test_pass_to_pass(self):
        self.assertEqual(add(0, 0), 0)

if __name__ == "__main__":
    unittest.main()
"""


def task() -> Task:
    return Task(
        task_id="synthetic-add-v1",
        suite_version="controls-v1",
        files=(("solution.py", "def add(a, b):\n    return a - b\n"),),
        writable_paths=("solution.py",),
        scorer=SCORER,
    )


def mock_submission(mode: str) -> Submission:
    if mode == "gold":
        return Submission((("solution.py", "def add(a, b):\n    return a + b\n"),))
    if mode == "empty":
        return Submission()
    if mode == "bad":
        return Submission((("solution.py", "def add(a, b):\n    return 0\n"),))
    raise ValueError(f"Unknown mock mode: {mode}")
