"""Run gold and negative scorer controls without any model spending."""

import argparse
import json
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import TextIO

from proving_ground.contracts import Task, trial_id
from proving_ground.manifests import dump_task, load_task
from proving_ground.scorer import RUNNER_HASH, DockerScorer
from proving_ground.store import RunStore
from proving_ground.synthetic import mock_submission, task


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["controls", "validate-task", "export-task"])
    parser.add_argument(
        "--task", type=Path, help="Trusted task manifest; scorer is executable code"
    )
    parser.add_argument("--image", default="python:3.12-slim")
    parser.add_argument(
        "--store", type=Path, help="SQLite evidence store; appends a run (created if missing)"
    )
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
            return _controls(args.image, fixture, stream, args.store)
    except BaseException:
        # Reserve-then-score avoids overwriting evidence, but an aborted run must not leave an
        # empty reservation that blocks the rerun.
        if args.output.exists() and args.output.stat().st_size == 0:
            args.output.unlink()
        raise


def _controls(image: str, fixture: "Task", stream: "TextIO", store_path: Path | None) -> int:
    scorer = DockerScorer(image)
    store = RunStore(store_path) if store_path else None
    run_id = uuid.uuid4().hex
    if store:
        store.create_run(run_id, "synthetic-controls")
    rows = []
    try:
        for mode in ("gold", "empty", "bad"):
            agent = f"mock-{mode}-v1"
            score = scorer.score(fixture, mock_submission(mode))
            if store:
                identity = store.add_trial(run_id, fixture, agent, 0, max_attempts=1)
                store.record_attempt(run_id, identity, score, image, RUNNER_HASH)
            rows.append({"mode": mode, "trial_id": trial_id(fixture, agent, 0), **asdict(score)})
    finally:
        if store:
            store.close()
    passed = all(
        row["outcome"] == "completed" and row["resolved"] == (row["mode"] == "gold") for row in rows
    )
    report = {
        "schema_version": 2,
        "synthetic": True,
        "scorer_runner_hash": RUNNER_HASH,
        "run_id": run_id if store else None,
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
