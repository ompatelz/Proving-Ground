"""SQLite evidence store: runs, trials, append-only attempts, one authoritative result per trial.

Infrastructure failures are retried as separate attempts and never become an agent outcome:
a trial that exhausts its attempts on infrastructure errors is ``infra_failed`` and is reported
separately from scored trials. Agent-side outcomes (completed, scorer_timeout, invalid_submission)
are terminal on first occurrence.
"""

import json
import sqlite3
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from proving_ground.contracts import Task, trial_id
from proving_ground.manifests import dump_task
from proving_ground.scorer import Score

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT;
CREATE TABLE runs (
    run_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    created_at TEXT NOT NULL
) STRICT;
CREATE TABLE trials (
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    trial_id TEXT NOT NULL,
    task_hash TEXT NOT NULL,
    task_manifest TEXT NOT NULL,
    agent_version TEXT NOT NULL,
    seed INTEGER NOT NULL CHECK (seed >= 0),
    max_attempts INTEGER NOT NULL CHECK (max_attempts BETWEEN 1 AND 20),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'scored', 'infra_failed')),
    final_attempt INTEGER,
    resolved INTEGER CHECK (resolved IN (0, 1)),
    PRIMARY KEY (run_id, trial_id),
    CHECK ((status = 'pending') = (final_attempt IS NULL)),
    CHECK ((status = 'scored') = (resolved IS NOT NULL))
) STRICT;
CREATE TABLE attempts (
    run_id TEXT NOT NULL,
    trial_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL CHECK (attempt_no >= 1),
    -- scorer_error (image-bound scoring, PostgreSQL platform only) is deliberately absent:
    -- DockerScorer, the only producer for this store, never returns it.
    outcome TEXT NOT NULL
        CHECK (outcome IN ('completed', 'infra_error', 'scorer_timeout', 'invalid_submission')),
    resolved INTEGER CHECK (resolved IN (0, 1)),
    detail TEXT NOT NULL,
    cases_json TEXT NOT NULL,
    image TEXT NOT NULL,
    runner_hash TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (run_id, trial_id, attempt_no),
    FOREIGN KEY (run_id, trial_id) REFERENCES trials(run_id, trial_id)
) STRICT;
CREATE TRIGGER attempts_append_only_update BEFORE UPDATE ON attempts
BEGIN SELECT RAISE(ABORT, 'attempts are append-only'); END;
CREATE TRIGGER attempts_append_only_delete BEFORE DELETE ON attempts
BEGIN SELECT RAISE(ABORT, 'attempts are append-only'); END;
CREATE TRIGGER trials_identity_immutable BEFORE UPDATE OF
    run_id, trial_id, task_hash, task_manifest, agent_version, seed, max_attempts ON trials
BEGIN SELECT RAISE(ABORT, 'trial definition is immutable'); END;
CREATE TRIGGER trials_final_once BEFORE UPDATE OF status ON trials
WHEN OLD.status != 'pending'
BEGIN SELECT RAISE(ABORT, 'trial already has a terminal result'); END;
CREATE TRIGGER trials_no_delete BEFORE DELETE ON trials
BEGIN SELECT RAISE(ABORT, 'trials are retained as evidence'); END;
"""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class StoreError(RuntimeError):
    """A rule of the evidence store was violated (not an infrastructure failure)."""


class RunStore:
    def __init__(self, path: Path, clock: Callable[[], str] = _utc_now) -> None:
        self._clock = clock
        fresh = not path.exists()
        self._db = sqlite3.connect(path, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        if fresh:
            self._db.executescript(_SCHEMA)
            self._db.execute(
                "INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),)
            )
        else:
            try:
                row = self._db.execute(
                    "SELECT value FROM meta WHERE key='schema_version'"
                ).fetchone()
            except sqlite3.DatabaseError:
                row = None
            if row is None or row["value"] != str(SCHEMA_VERSION):
                self._db.close()
                raise StoreError("Unsupported or non-store database file")

    def close(self) -> None:
        self._db.close()

    def create_run(self, run_id: str, label: str) -> None:
        if not run_id or not label:
            raise ValueError("run_id and label are required")
        try:
            self._db.execute("INSERT INTO runs VALUES (?, ?, ?)", (run_id, label, self._clock()))
        except sqlite3.IntegrityError as exc:
            raise StoreError(f"Run already exists: {run_id}") from exc

    def add_trial(
        self, run_id: str, task: Task, agent_version: str, seed: int, max_attempts: int = 3
    ) -> str:
        identity = trial_id(task, agent_version, seed)
        try:
            self._db.execute(
                "INSERT INTO trials (run_id, trial_id, task_hash, task_manifest, agent_version,"
                " seed, max_attempts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_id, identity, task.digest, dump_task(task), agent_version, seed, max_attempts),
            )
        except sqlite3.IntegrityError as exc:
            raise StoreError(f"Cannot add trial {identity[:12]} to run {run_id}: {exc}") from exc
        return identity

    def record_attempt(
        self, run_id: str, trial: str, score: Score, image: str, runner_hash: str
    ) -> int:
        """Append an attempt and, if it is terminal, finalize the trial atomically."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            row = self._db.execute(
                "SELECT status, max_attempts FROM trials WHERE run_id=? AND trial_id=?",
                (run_id, trial),
            ).fetchone()
            if row is None:
                raise StoreError("Unknown trial")
            if row["status"] != "pending":
                raise StoreError("Trial already has a terminal result")
            count: int = self._db.execute(
                "SELECT COUNT(*) FROM attempts WHERE run_id=? AND trial_id=?", (run_id, trial)
            ).fetchone()[0]
            number = count + 1
            resolved = None if score.resolved is None else int(score.resolved)
            self._db.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    trial,
                    number,
                    score.outcome,
                    resolved,
                    score.detail,
                    json.dumps([asdict(case) for case in score.cases], separators=(",", ":")),
                    image,
                    runner_hash,
                    self._clock(),
                ),
            )
            if score.outcome != "infra_error":
                # Agent-side outcome: a timeout or invalid submission counts as unresolved.
                self._finalize(run_id, trial, "scored", number, int(bool(score.resolved)))
            elif number >= row["max_attempts"]:
                self._finalize(run_id, trial, "infra_failed", number, None)
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        return number

    def _finalize(
        self, run_id: str, trial: str, status: str, attempt: int, resolved: int | None
    ) -> None:
        self._db.execute(
            "UPDATE trials SET status=?, final_attempt=?, resolved=? WHERE run_id=? AND trial_id=?",
            (status, attempt, resolved, run_id, trial),
        )

    def summary(self, run_id: str) -> dict[str, Any]:
        """Aggregate recomputable from stored rows; infra failures are never agent failures."""
        if self._db.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone() is None:
            raise StoreError("Unknown run")
        rows = self._db.execute(
            "SELECT status, resolved, COUNT(*) AS n FROM trials WHERE run_id=?"
            " GROUP BY status, resolved",
            (run_id,),
        ).fetchall()
        counts = {"pending": 0, "infra_failed": 0, "resolved": 0, "unresolved": 0}
        for row in rows:
            if row["status"] == "scored":
                counts["resolved" if row["resolved"] else "unresolved"] += row["n"]
            else:
                counts[row["status"]] += row["n"]
        attempts = self._db.execute(
            "SELECT COUNT(*) FROM attempts WHERE run_id=?", (run_id,)
        ).fetchone()[0]
        infra = self._db.execute(
            "SELECT COUNT(*) FROM attempts WHERE run_id=? AND outcome='infra_error'", (run_id,)
        ).fetchone()[0]
        return {**counts, "attempts": attempts, "infra_error_attempts": infra}

    def trials(self, run_id: str) -> list[dict[str, Any]]:
        """Inspect pending and terminal work without modifying evidence."""
        self.summary(run_id)  # Reject an unknown run rather than an empty-looking report.
        rows = self._db.execute(
            "SELECT trial_id, task_hash, agent_version, seed, status, final_attempt, resolved"
            " FROM trials WHERE run_id=? ORDER BY trial_id",
            (run_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def load_task(self, run_id: str, trial: str) -> Task:
        """Reload the stored task and verify it still matches the recorded hash."""
        from proving_ground.manifests import loads_task

        row = self._db.execute(
            "SELECT task_hash, task_manifest FROM trials WHERE run_id=? AND trial_id=?",
            (run_id, trial),
        ).fetchone()
        if row is None:
            raise StoreError("Unknown trial")
        task = loads_task(row["task_manifest"])
        if task.digest != row["task_hash"]:
            raise StoreError("Stored task manifest no longer matches its recorded hash")
        return task
