import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from proving_ground.cli import main
from proving_ground.scorer import CaseResult, Score
from proving_ground.store import RunStore, StoreError
from proving_ground.synthetic import task

PASS = Score("completed", True, "exit=0", (CaseResult("t.a", "passed"),))
FAIL = Score("completed", False, "exit=1", (CaseResult("t.a", "failed"),))
INFRA = Score("infra_error", None, "Docker engine is unavailable")


@pytest.fixture
def store(tmp_path: Path) -> RunStore:
    opened = RunStore(tmp_path / "evidence.db", clock=lambda: "2026-12-06T00:00:00+00:00")
    opened.create_run("r1", "test")
    return opened


def _trial(store: RunStore, attempts: int = 3, seed: int = 0) -> str:
    return store.add_trial("r1", task(), "agent-v1", seed, max_attempts=attempts)


def test_infra_retry_then_success_has_one_final_result(store: RunStore) -> None:
    trial = _trial(store)
    assert store.record_attempt("r1", trial, INFRA, "img", "rh") == 1
    assert store.summary("r1")["pending"] == 1
    assert store.record_attempt("r1", trial, PASS, "img", "rh") == 2
    summary = store.summary("r1")
    assert summary == {
        "pending": 0,
        "infra_failed": 0,
        "resolved": 1,
        "unresolved": 0,
        "attempts": 2,
        "infra_error_attempts": 1,
    }
    with pytest.raises(StoreError, match="terminal"):
        store.record_attempt("r1", trial, FAIL, "img", "rh")


def test_exhausted_infra_failures_are_not_agent_failures(store: RunStore) -> None:
    trial = _trial(store, attempts=2)
    store.record_attempt("r1", trial, INFRA, "img", "rh")
    store.record_attempt("r1", trial, INFRA, "img", "rh")
    summary = store.summary("r1")
    assert summary["infra_failed"] == 1
    assert summary["unresolved"] == 0 and summary["resolved"] == 0


@pytest.mark.parametrize(
    "score",
    [FAIL, Score("scorer_timeout", None, "slow"), Score("invalid_submission", None, "bad path")],
)
def test_agent_side_outcomes_are_final_and_unresolved(store: RunStore, score: Score) -> None:
    trial = _trial(store)
    store.record_attempt("r1", trial, score, "img", "rh")
    assert store.summary("r1")["unresolved"] == 1
    with pytest.raises(StoreError):
        store.record_attempt("r1", trial, PASS, "img", "rh")


def test_unknown_trial_and_duplicate_trial_rejected(store: RunStore) -> None:
    with pytest.raises(StoreError):
        store.record_attempt("r1", "missing", PASS, "img", "rh")
    _trial(store)
    with pytest.raises(StoreError):
        _trial(store)
    assert _trial(store, seed=1)


def test_evidence_is_immutable_at_the_database_layer(tmp_path: Path, store: RunStore) -> None:
    trial = _trial(store, attempts=2)
    store.record_attempt("r1", trial, INFRA, "img", "rh")
    store.record_attempt("r1", trial, FAIL, "img", "rh")
    store.close()
    raw = sqlite3.connect(tmp_path / "evidence.db")
    for statement in (
        "UPDATE attempts SET resolved = 1",
        "DELETE FROM attempts",
        "UPDATE trials SET task_manifest = '{}'",
        "UPDATE trials SET seed = 9",
        "UPDATE trials SET status = 'scored', final_attempt = 1, resolved = 1",
        "DELETE FROM trials",
    ):
        with pytest.raises(sqlite3.DatabaseError):
            raw.execute(statement)
    raw.close()


def test_stored_task_roundtrips_and_detects_tampering(tmp_path: Path, store: RunStore) -> None:
    trial = _trial(store)
    assert store.load_task("r1", trial) == task()
    store.close()
    raw = sqlite3.connect(tmp_path / "evidence.db")
    raw.execute("DROP TRIGGER trials_identity_immutable")
    manifest = json.loads(raw.execute("SELECT task_manifest FROM trials").fetchone()[0])
    manifest["task"]["scorer"] += "# tampered"
    raw.execute("UPDATE trials SET task_manifest = ?", (json.dumps(manifest),))
    raw.commit()
    raw.close()
    reopened = RunStore(tmp_path / "evidence.db")
    with pytest.raises(StoreError, match="hash"):
        reopened.load_task("r1", trial)


def test_failed_attempt_write_rolls_back(store: RunStore) -> None:
    trial = _trial(store)
    bad = Score("completed", True, "x", ())
    with patch("proving_ground.store.json.dumps", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            store.record_attempt("r1", trial, bad, "img", "rh")
    assert store.summary("r1")["attempts"] == 0
    assert store.record_attempt("r1", trial, PASS, "img", "rh") == 1


def test_reopen_persists_and_rejects_foreign_database(tmp_path: Path) -> None:
    path = tmp_path / "evidence.db"
    first = RunStore(path)
    first.create_run("r1", "x")
    first.close()
    assert RunStore(path).summary("r1")["attempts"] == 0
    foreign = tmp_path / "foreign.db"
    connection = sqlite3.connect(foreign)
    connection.execute("CREATE TABLE other (a)")
    connection.commit()
    connection.close()
    with pytest.raises(StoreError):
        RunStore(foreign)


def test_controls_cli_persists_run_evidence(tmp_path: Path) -> None:
    database = tmp_path / "evidence.db"
    output = tmp_path / "report.json"
    results = [PASS, FAIL, FAIL]
    argv = ["pg", "controls", "--output", str(output), "--store", str(database)]
    with patch("sys.argv", argv), patch("proving_ground.cli.DockerScorer") as scorer:
        scorer.return_value.score.side_effect = results
        assert main() == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    store = RunStore(database)
    summary = store.summary(report["run_id"])
    assert summary["resolved"] == 1 and summary["unresolved"] == 2 and summary["attempts"] == 3
    assert store.load_task(report["run_id"], report["trials"][0]["trial_id"]) == task()


def test_scorer_error_is_not_storable_and_leaves_trial_pending(store: RunStore) -> None:
    # scorer_error only comes from image-bound scoring (PostgreSQL platform), never DockerScorer.
    trial = _trial(store)
    with pytest.raises(sqlite3.IntegrityError):
        store.record_attempt("r1", trial, Score("scorer_error", None, "x"), "img", "rh")
    assert store.summary("r1")["pending"] == 1 and store.summary("r1")["attempts"] == 0
