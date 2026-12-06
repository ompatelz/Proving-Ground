"""Run gold and negative scorer controls without any model spending."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from proving_ground.contracts import trial_id
from proving_ground.scorer import DockerScorer
from proving_ground.synthetic import mock_submission, task


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["controls"])
    parser.add_argument("--image", default="python:3.12-slim")
    parser.add_argument("--output", type=Path, default=Path("artifacts/controls.json"))
    args = parser.parse_args()
    fixture = task()
    scorer = DockerScorer(args.image)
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
        "schema_version": 1,
        "synthetic": True,
        "task_hash": fixture.digest,
        "image": args.image,
        "controls_passed": passed,
        "trials": rows,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation preserves evidence rather than overwriting a prior run.
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2)
    print(json.dumps(report, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
