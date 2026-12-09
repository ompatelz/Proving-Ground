import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from proving_ground.cli import main
from proving_ground.scorer import Score
from proving_ground.store import RunStore, StoreError


def test_interruption_retains_all_planned_trials(tmp_path: Path) -> None:
    database = tmp_path / "runs.db"
    output = tmp_path / "report.json"
    argv = ["pg", "controls", "--store", str(database), "--output", str(output)]
    with patch("sys.argv", argv), patch("proving_ground.cli.DockerScorer") as scorer:
        scorer.return_value.score.side_effect = [
            Score("completed", True, "ok"),
            KeyboardInterrupt(),
        ]
        with pytest.raises(KeyboardInterrupt):
            main()
    with sqlite3.connect(database) as raw:
        run_id = raw.execute("SELECT run_id FROM runs").fetchone()[0]
    store = RunStore(database)
    try:
        assert store.summary(run_id)["resolved"] == 1
        assert store.summary(run_id)["pending"] == 2
        assert len(store.trials(run_id)) == 3
    finally:
        store.close()
    assert not output.exists()  # Empty reservation is released; database evidence survives.


def test_summary_reports_existing_run_without_scoring(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "runs.db"
    store = RunStore(database)
    store.create_run("r1", "test")
    store.close()
    before = database.read_bytes()
    argv = ["pg", "summary", "--store", str(database), "--run-id", "r1"]
    with patch("sys.argv", argv), patch("proving_ground.cli.DockerScorer") as scorer:
        assert main() == 0
    scorer.assert_not_called()
    assert json.loads(capsys.readouterr().out)["trials"] == []
    assert database.read_bytes() == before


def test_summary_never_creates_missing_database(tmp_path: Path) -> None:
    missing = tmp_path / "missing.db"
    with patch("sys.argv", ["pg", "summary", "--store", str(missing), "--run-id", "r"]):
        with pytest.raises(SystemExit) as exc:
            main()
    assert exc.value.code == 2
    assert not missing.exists()


def test_unknown_run_is_not_empty_summary(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    try:
        with pytest.raises(StoreError, match="Unknown run"):
            store.summary("missing")
        with pytest.raises(StoreError, match="Unknown run"):
            store.trials("missing")
    finally:
        store.close()
