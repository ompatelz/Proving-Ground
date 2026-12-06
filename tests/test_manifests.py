import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from proving_ground.cli import main
from proving_ground.manifests import MAX_MANIFEST_BYTES, dump_task, load_task
from proving_ground.scorer import Score
from proving_ground.synthetic import task


def test_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "task.json"
    path.write_text(dump_task(task()), encoding="utf-8")
    assert load_task(path) == task()
    assert load_task(path).digest == task().digest


@pytest.mark.parametrize("value", [True, 2, "1", None])
def test_unknown_schema(tmp_path: Path, value: object) -> None:
    data = json.loads(dump_task(task()))
    data["schema_version"] = value
    path = tmp_path / "task.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        load_task(path)


@pytest.mark.parametrize(
    "change",
    [
        "unknown",
        "traversal",
        "content_type",
        "duplicate_writable",
        "surrogate",
        "surrogate_scorer",
        "padded_id",
    ],
)
def test_invalid_task(tmp_path: Path, change: str) -> None:
    data = json.loads(dump_task(task()))
    spec = data["task"]
    if change == "unknown":
        spec["ignored_field"] = "must reject"
    elif change == "traversal":
        spec["files"] = {"../escape.py": "pass"}
    elif change == "content_type":
        spec["files"]["solution.py"] = 42
    elif change == "surrogate":
        spec["files"]["solution.py"] = "\ud800"
    elif change == "surrogate_scorer":
        spec["scorer"] = "\udfff"
    elif change == "padded_id":
        spec["task_id"] = " padded "
    else:
        spec["writable_paths"] *= 2
    path = tmp_path / "task.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        load_task(path)


def test_duplicate_keys_and_oversize_rejected(tmp_path: Path) -> None:
    path = tmp_path / "task.json"
    path.write_text('{"schema_version":1,"schema_version":1}', encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate JSON"):
        load_task(path)
    path.write_bytes(b" " * (MAX_MANIFEST_BYTES + 1))
    with pytest.raises(ValueError, match="1 MB"):
        load_task(path)


def test_deeply_nested_json_is_a_value_error(tmp_path: Path) -> None:
    path = tmp_path / "task.json"
    path.write_text("[" * 200_000 + "]" * 200_000, encoding="utf-8")
    with pytest.raises(ValueError, match="nesting"):
        load_task(path)


def test_order_does_not_change_identity() -> None:
    original = replace(task(), files=(("b.py", "b"), ("a.py", "a")), writable_paths=("a.py",))
    assert original.digest == replace(original, files=tuple(reversed(original.files))).digest


def test_existing_output_does_not_run_scorer(tmp_path: Path) -> None:
    output = tmp_path / "existing.json"
    output.write_text("previous evidence", encoding="utf-8")
    with patch("sys.argv", ["pg", "controls", "--output", str(output)]):
        with patch("proving_ground.cli.DockerScorer") as scorer:
            with pytest.raises(SystemExit) as exc:
                main()
    assert exc.value.code == 2
    scorer.assert_not_called()
    assert output.read_text(encoding="utf-8") == "previous evidence"


def test_report_contains_reconstructable_input(tmp_path: Path) -> None:
    output = tmp_path / "report.json"
    results = [Score("completed", True, "ok"), Score("completed", False, "fail")]
    with patch("sys.argv", ["pg", "controls", "--output", str(output)]):
        with patch("proving_ground.cli.DockerScorer") as scorer:
            scorer.return_value.score.side_effect = [*results, results[-1]]
            assert main() == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    manifest = tmp_path / "recovered.json"
    manifest.write_text(json.dumps(report["task_manifest"]), encoding="utf-8")
    assert load_task(manifest).digest == report["task_hash"]


def test_aborted_run_releases_empty_output_reservation(tmp_path: Path) -> None:
    output = tmp_path / "report.json"
    with patch("sys.argv", ["pg", "controls", "--output", str(output)]):
        with patch("proving_ground.cli.DockerScorer") as scorer:
            scorer.return_value.score.side_effect = RuntimeError("boom")
            with pytest.raises(RuntimeError):
                main()
    assert not output.exists()
