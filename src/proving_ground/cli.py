"""Run gold and negative scorer controls without any model spending."""

import argparse
import json
import sys
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import TextIO

from proving_ground.contracts import Task, trial_id
from proving_ground.manifests import dump_task, load_task
from proving_ground.scorer import RUNNER_HASH, DockerScorer
from proving_ground.store import RunStore, StoreError
from proving_ground.synthetic import mock_submission, task


def main() -> int:
    from proving_ground.platform_cli import COMMANDS
    from proving_ground.platform_cli import main as platform_main

    if len(sys.argv) > 1 and sys.argv[1] in COMMANDS:
        return platform_main(sys.argv[1:])
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="platform commands (run '<command> --help'): " + ", ".join(COMMANDS),
    )
    parser.add_argument("command", choices=["controls", "validate-task", "export-task", "summary"])
    parser.add_argument("--run-id", help="Stored run ID to inspect")
    parser.add_argument(
        "--task", type=Path, help="Trusted task manifest; scorer is executable code"
    )
    parser.add_argument("--image", default="python:3.12-slim")
    parser.add_argument(
        "--store", type=Path, help="SQLite evidence store; appends a run (created if missing)"
    )
    parser.add_argument("--output", type=Path, default=Path("artifacts/controls.json"))
    args = parser.parse_args()
    if args.command == "summary":
        if not args.store or not args.store.is_file() or not args.run_id:
            parser.error("summary requires an existing --store and --run-id")
        try:
            store = RunStore(args.store)
            try:
                print(
                    json.dumps(
                        {
                            "run_id": args.run_id,
                            "summary": store.summary(args.run_id),
                            "trials": store.trials(args.run_id),
                        },
                        indent=2,
                    )
                )
            finally:
                store.close()
        except StoreError as exc:
            parser.error(str(exc))
        return 0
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
    rows = []
    try:
        if store:
            store.create_run(run_id, "synthetic-controls")
            # Persist the entire plan before any external execution. A killed process leaves
            # visible pending work, including the trial whose scorer never returned.
            for mode in ("gold", "empty", "bad"):
                store.add_trial(run_id, fixture, f"mock-{mode}-v1", 0, max_attempts=1)
            print(f"Stored run: {run_id}", file=sys.stderr, flush=True)
        for mode in ("gold", "empty", "bad"):
            agent = f"mock-{mode}-v1"
            score = scorer.score(fixture, mock_submission(mode))
            if store:
                identity = trial_id(fixture, agent, 0)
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
