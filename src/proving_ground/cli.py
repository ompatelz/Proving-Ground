"""Run gold and negative scorer controls without any model spending."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path
from typing import TextIO

from proving_ground.contracts import Task, trial_id
from proving_ground.manifests import dump_task, load_task
from proving_ground.scorer import RUNNER_HASH, DockerScorer
from proving_ground.synthetic import mock_submission, task


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["controls", "validate-task", "export-task"])
    parser.add_argument(
        "--task", type=Path, help="Trusted task manifest; scorer is executable code"
    )
    parser.add_argument("--image", default="python:3.12-slim")
    parser.add_argument("--output", type=Path, default=Path("artifacts/controls.json"))
    args = parser.parse_args()
    try:
        fixture = load_task(args.task) if args.task else task()
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.command == "validate-task":
        print(json.dumps({"task_id": fixture.task_id, "task_hash": fixture.digest}))
        return 0
    if args.command == "export-task":
        print(dump_task(fixture), end="")
        return 0
    if args.task:
        parser.error(
            "controls uses the bundled fixture; custom-task execution is not supported yet"
        )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    try:
        stream = args.output.open("x", encoding="utf-8")
    except OSError as exc:
        parser.error(str(exc))
    try:
        with stream:
            return _controls(args.image, fixture, stream)
    except BaseException:
        # Reserve-then-score avoids overwriting evidence, but an aborted run must not leave an
        # empty reservation that blocks the rerun.
        if args.output.exists() and args.output.stat().st_size == 0:
            args.output.unlink()
        raise


def _controls(image: str, fixture: "Task", stream: "TextIO") -> int:
    scorer = DockerScorer(image)
    rows = []
    for mode in ("gold", "empty", "bad"):
        rows.append(
            {
                "mode": mode,
                "trial_id": trial_id(fixture, f"mock-{mode}-v1", 0),
                **asdict(scorer.score(fixture, mock_submission(mode))),
            }
        )
    passed = all(
        row["outcome"] == "completed" and row["resolved"] == (row["mode"] == "gold") for row in rows
    )
    report = {
        "schema_version": 2,
        "synthetic": True,
        "scorer_runner_hash": RUNNER_HASH,
        "task_hash": fixture.digest,
        "image": image,
        "task_manifest": json.loads(dump_task(fixture)),
        "controls_passed": passed,
        "trials": rows,
    }
    json.dump(report, stream, indent=2)
    print(json.dumps(report, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
