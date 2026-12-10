"""QUEUE-ONLY microbenchmark of the Proving Ground work queue on a real, isolated PostgreSQL.

It drives the real registry / lease / complete interfaces (suite import, agent registration, run
creation, ``leases.claim``, ``leases.complete``, ``leases.fail_attempt``) with fixture results only:
no Docker sandbox, no model, no scorer, no network. It measures database queue overhead, NOT
end-to-end agent throughput and NOT benchmark quality. See docs/BENCHMARKS.md.

    uv run python tools/benchmark_queue.py --trials 1000 --workers 4 --seed 1

By default it starts its own throwaway ``postgres:17-alpine`` container on a random loopback port
(or creates a fresh database on the server given by ``--admin-url``). Nothing else is touched.
"""

import argparse
import csv
import json
import math
import os
import platform
import random
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from proving_ground import leases, registry
from proving_ground import synthetic_suite as syn
from proving_ground.db import Conn, migrate

MAX_TRIALS = 20_000  # resource bound: refuse bigger workloads
MAX_WORKERS = 64
DB_TIMEOUT_DEFAULT_S = 15.0  # admin/setup connects outside a Config
SHUTDOWN_GRACE_S = 10.0  # bounded wait for threads/pool after a stop request
TASKS_PER_SEED = len(syn.tasks())
SCHEMA = "pg-queue-benchmark/1"
LABEL = "QUEUE-ONLY microbenchmark: not end-to-end agent throughput, not benchmark quality"


@dataclass(frozen=True)
class Config:
    trials: int = 1000
    runs: int = 5
    workers: int = 4
    concurrency: int = 8  # declared per-run cap on simultaneously running trials
    max_attempts: int = 3
    seed: int = 1
    warmup: int = 50  # first N claimed trials are excluded from latency/throughput statistics
    retry_rate: float = 0.0  # probability an attempt is reported as an infra failure (retried)
    work_ms: float = 0.0  # fixture "service time" slept between claim and complete
    lease_s: int = 60
    deadline_s: float = 600.0  # workload bound (from all-queued instant to workers joined)
    db_timeout_s: float = 15.0  # per-call bound on DB connect / pool checkout / statement / lock

    def validate(self) -> None:
        ints = ("trials", "runs", "workers", "concurrency", "max_attempts", "warmup", "lease_s")
        for name in ints:
            if type(getattr(self, name)) is not int:
                raise ValueError(f"{name} must be an integer")
        if not 1 <= self.trials <= MAX_TRIALS:
            raise ValueError(f"trials must be in [1, {MAX_TRIALS}]")
        if not 1 <= self.workers <= MAX_WORKERS:
            raise ValueError(f"workers must be in [1, {MAX_WORKERS}]")
        if not 1 <= self.concurrency <= 64 or not 1 <= self.max_attempts <= 10:
            raise ValueError("concurrency must be 1..64 and max_attempts 1..10")
        if not 1 <= self.runs <= 100 or not 1 <= self.lease_s <= 3600:
            raise ValueError("runs must be 1..100 and lease_s 1..3600")
        per = TASKS_PER_SEED * self.runs
        if self.trials % per or not 1 <= self.trials // per <= 100:
            raise ValueError(
                f"trials must equal runs x {TASKS_PER_SEED} tasks x seeds (1..100 seeds per run)"
            )
        if not 0 <= self.warmup < self.trials:
            raise ValueError("warmup must be in [0, trials)")
        for name in ("retry_rate", "work_ms", "deadline_s", "db_timeout_s"):
            value = getattr(self, name)
            if not isinstance(value, int | float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be a finite non-negative number")
        if self.retry_rate >= 1 or self.work_ms > 1000:
            raise ValueError("retry_rate must be < 1 and work_ms <= 1000")
        if not 1 <= self.deadline_s <= 7200:
            raise ValueError("deadline_s must be in [1, 7200]")
        if not 1 <= self.db_timeout_s <= 300:
            raise ValueError("db_timeout_s must be in [1, 300]")


# -- statistics ---------------------------------------------------------------------------------
def percentile(sorted_values: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile of an ascending list (q in [0, 100])."""
    if not sorted_values:
        raise ValueError("no samples")
    if not 0 <= q <= 100:
        raise ValueError("q must be in [0, 100]")
    pos = (len(sorted_values) - 1) * q / 100
    lo, hi = math.floor(pos), math.ceil(pos)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def summarize(values: Sequence[float]) -> dict[str, float | int | None]:
    if not values:
        return {
            "n": 0,
            "min": None,
            "mean": None,
            "p50": None,
            "p95": None,
            "p99": None,
            "max": None,
        }
    s = sorted(values)
    return {
        "n": len(s),
        "min": s[0],
        "mean": sum(s) / len(s),
        "p50": percentile(s, 50),
        "p95": percentile(s, 95),
        "p99": percentile(s, 99),
        "max": s[-1],
    }


def bounded_conninfo(url: str, timeout_s: float) -> str:
    """Add connect and TCP user timeouts so an unreachable server cannot block a connect forever."""
    return make_conninfo(
        url, connect_timeout=max(1, int(timeout_s)), tcp_user_timeout=int(timeout_s * 1000)
    )


def bounded_pool(db_url: str, cfg: Config) -> ConnectionPool[Conn]:
    """Pool with connect, checkout, statement and lock waits each bounded by db_timeout_s."""
    ms = int(cfg.db_timeout_s * 1000)
    return ConnectionPool(
        bounded_conninfo(db_url, cfg.db_timeout_s),
        min_size=1,
        max_size=cfg.workers + 3,
        timeout=cfg.db_timeout_s,
        kwargs={
            "row_factory": dict_row,
            "options": f"-c statement_timeout={ms} -c lock_timeout={ms}",
        },
        open=True,
    )


# -- isolated database --------------------------------------------------------------------------
def _docker(*args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
    )


@contextmanager
def isolated_database(admin_url: str | None) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield (database url, info). Owns a throwaway container, or a fresh database on a server."""
    if admin_url:
        name = f"bench_{uuid.uuid4().hex[:10]}"
        ident = sql.Identifier(name)
        with psycopg.connect(
            bounded_conninfo(admin_url, DB_TIMEOUT_DEFAULT_S), autocommit=True
        ) as conn:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(ident))
        # conninfo parsing (URI + query, or keyword DSN) with dbname forced to the created database
        url = bounded_conninfo(make_conninfo(admin_url, dbname=name), DB_TIMEOUT_DEFAULT_S)
        try:
            migrate(url)
            yield url, {"mode": "fresh database on supplied server", "database": name}
        finally:
            with psycopg.connect(
                bounded_conninfo(admin_url, DB_TIMEOUT_DEFAULT_S), autocommit=True
            ) as conn:
                conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(ident))
        return
    container = f"pg-bench-{uuid.uuid4().hex[:8]}"
    started = _docker(
        "run", "-d", "--rm", "--name", container, "-e", "POSTGRES_PASSWORD=pg", "-e",
        "POSTGRES_USER=pg", "-p", "127.0.0.1::5432", "--pull=never", "postgres:17-alpine",
    )  # fmt: skip
    if started.returncode != 0:
        raise RuntimeError(f"could not start postgres container: {started.stderr.strip()[:300]}")
    try:
        port = (
            _docker("port", container, "5432/tcp").stdout.strip().splitlines()[0].rsplit(":", 1)[1]
        )
        url = f"postgresql://pg:pg@127.0.0.1:{port}/postgres?connect_timeout=5"
        for _ in range(60):
            try:
                psycopg.connect(url, connect_timeout=2).close()
                break
            except psycopg.OperationalError:
                time.sleep(1)
        else:
            raise RuntimeError("postgres did not become ready")
        image = _docker("image", "inspect", "--format", "{{.Id}}", "postgres:17-alpine")
        migrate(url)
        yield (
            url,
            {
                "mode": "throwaway docker container (default postgres.conf, no tuning)",
                "container": container,
                "image": "postgres:17-alpine",
                "image_id": image.stdout.strip(),
            },
        )
    finally:
        _docker("rm", "-fv", container)  # -v: also its anonymous data volume


def _ram_bytes() -> int | None:
    try:
        if os.name == "nt":
            import ctypes

            class Mem(ctypes.Structure):
                _fields_ = [("l", ctypes.c_ulong), ("p", ctypes.c_ulong)] + [
                    (f"f{i}", ctypes.c_ulonglong) for i in range(7)
                ]

            m = Mem()
            m.l = ctypes.sizeof(Mem)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))  # type: ignore[attr-defined]
            return int(m.f0)
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (OSError, ValueError, AttributeError):
        return None


def environment(conn: Conn | None, db_info: dict[str, Any]) -> dict[str, Any]:
    def git(*a: str) -> str:
        out = subprocess.run(["git", *a], capture_output=True, text=True, check=False)
        return out.stdout.strip()

    pg = conn.execute("SELECT version() AS v").fetchone() if conn else None
    return {
        "commit": git("rev-parse", "HEAD") or "unknown",
        "git_dirty": bool(git("status", "--porcelain", "--", "src", "tools")),
        "python": sys.version.split()[0],
        "python_impl": platform.python_implementation(),
        "postgres": pg["v"] if pg else None,
        "database": db_info,
        "os": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "logical_cpus": os.cpu_count(),
        "ram_bytes": _ram_bytes(),
        "note": "PostgreSQL runs in Docker (on Windows: inside the Docker Desktop Linux VM)",
    }


# -- workload -----------------------------------------------------------------------------------
def _setup(pool: Any, cfg: Config) -> list[str]:
    """Create the runs through the real registry. Returns run ids."""
    seeds_per_run = cfg.trials // (TASKS_PER_SEED * cfg.runs)
    run_ids = []
    with pool.connection() as c:
        suite = syn.import_body("queue-bench")
        registry.import_suite(c, suite)
        for i in range(cfg.runs):
            agent = registry.register_agent(
                c,
                {
                    "name": f"bench-agent-{i}",
                    "version": "1",
                    "adapter": "mock",
                    "image": "python:3.12-slim",
                    "model": syn.MODEL,
                    "source_revision": "benchmark",
                    "config": {"patches": syn.gold_patches()},
                },
            )
            run = registry.create_run(
                c,
                {
                    "client_request_id": f"qb-{cfg.seed}-{i}",
                    "agent": {"agent_id": agent["agent_id"]},
                    "suite": {"suite_id": "queue-bench", "version": "synthetic-v1"},
                    "seeds": list(range(i * seeds_per_run, (i + 1) * seeds_per_run)),
                    "scorer_version": "fixture",
                    "analysis_version": "fixture",
                    "concurrency": cfg.concurrency,
                    "max_attempts": cfg.max_attempts,
                },
            )
            run_ids.append(run["run_id"])
    return run_ids


def _outstanding(pool: Any, run_ids: list[str]) -> tuple[int, int]:
    """(queued, running) trial counts for the benchmark's runs."""
    with pool.connection() as c:
        row = c.execute(
            "SELECT count(*) FILTER (WHERE status='queued') AS q,"
            " count(*) FILTER (WHERE status='running') AS r FROM trials WHERE run_id = ANY(%s)",
            (run_ids,),
        ).fetchone()
    return int(row["q"]), int(row["r"])


def run_benchmark(db_url: str, cfg: Config, db_info: dict[str, Any]) -> dict[str, Any]:
    cfg.validate()
    pool = bounded_pool(db_url, cfg)
    try:
        run_ids = _setup(pool, cfg)
        run_index = {r: i for i, r in enumerate(run_ids)}
        lock = threading.Lock()
        rows: list[dict[str, Any]] = []
        errors: list[str] = []
        inflight: Counter[str] = Counter()
        max_inflight: Counter[str] = Counter()
        recorded: Counter[str] = Counter()
        duplicates = 0
        empty_polls = 0
        none_while_queued = 0
        stop_sampler = threading.Event()
        stop = threading.Event()  # set on deadline or first worker error; workers exit promptly
        db_max_running: Counter[str] = Counter()

        def sampler() -> None:
            while not stop_sampler.is_set():
                try:
                    with pool.connection() as c:
                        for r in c.execute(
                            "SELECT run_id, count(*) AS n FROM trials WHERE run_id = ANY(%s)"
                            " AND status='running' GROUP BY run_id",
                            (run_ids,),
                        ):
                            db_max_running[r["run_id"]] = max(db_max_running[r["run_id"]], r["n"])
                except psycopg.Error as exc:
                    errors.append(f"sampler: {exc}")
                stop_sampler.wait(0.05)

        t0 = time.perf_counter()  # all trials are queued (committed) before this instant

        def worker(wid: int) -> None:
            nonlocal duplicates, empty_polls, none_while_queued
            name = f"bench-{wid}"
            while not stop.is_set():
                a = time.perf_counter()
                try:
                    with pool.connection() as c:
                        claim = leases.claim(c, name, cfg.lease_s)
                except Exception as exc:  # noqa: BLE001 - recorded, never hidden
                    with lock:
                        errors.append(f"claim: {type(exc).__name__}: {exc}")
                    stop.set()
                    return
                b = time.perf_counter()
                if claim is None:
                    queued, running = _outstanding(pool, run_ids)
                    if queued + running == 0:
                        return
                    with lock:
                        empty_polls += 1
                        if queued:  # nothing claimable returned although work was queued
                            none_while_queued += 1
                    stop.wait(0.002)
                    continue
                rid, tid = claim["run_id"], claim["trial_id"]
                with lock:
                    inflight[rid] += 1
                    max_inflight[rid] = max(max_inflight[rid], inflight[rid])
                # keyed on stable workload identity (not the random trial id) so reruns match
                key = f"{cfg.seed}:{run_index[rid]}:{claim['task_id']}:{claim['seed']}"
                rng = random.Random(f"{key}:{claim['attempt_no']}")
                fail = rng.random() < cfg.retry_rate
                if cfg.work_ms:
                    stop.wait(cfg.work_ms / 1000)
                outcome = "infra_retry" if fail else "completed"
                with lock:
                    inflight[rid] -= 1
                c0 = time.perf_counter()
                try:
                    with pool.connection() as c:
                        if fail:
                            leases.fail_attempt(
                                c, tid, claim["attempt_no"], claim["token"], "injected"
                            )
                        else:
                            res = leases.complete(
                                c, tid, claim["attempt_no"], claim["token"], "completed",
                                rng.random() < 0.5, "fixture", [],
                                {"synthetic_or_observed": "synthetic", "tool": "benchmark_queue"},
                                {"agent_log": b"fixture-log\n" * 4}, 1,
                            )  # fmt: skip
                            with lock:
                                if res == "recorded":
                                    recorded[tid] += 1
                                else:
                                    duplicates += 1
                except Exception as exc:  # noqa: BLE001
                    with lock:
                        errors.append(f"finish: {type(exc).__name__}: {exc}")
                    stop.set()  # trial stays running (never reaped here)
                    return
                c1 = time.perf_counter()
                with lock:
                    rows.append(
                        {
                            "trial_id": tid,
                            "run": run_index[rid],
                            "attempt_no": claim["attempt_no"],
                            "worker": wid,
                            "claim_start_s": a - t0,
                            "claim_return_s": b - t0,
                            "claim_ms": (b - a) * 1000,
                            "finish_ms": (c1 - c0) * 1000,
                            "finished_s": c1 - t0,
                            "outcome": outcome,
                        }
                    )

        sample = threading.Thread(target=sampler, daemon=True)
        sample.start()
        threads = [
            threading.Thread(target=worker, args=(i,), daemon=True) for i in range(cfg.workers)
        ]
        [t.start() for t in threads]
        deadline = t0 + cfg.deadline_s
        for t in threads:
            t.join(max(0.0, deadline - time.perf_counter()))
        stopped = "complete"
        if any(t.is_alive() for t in threads):
            stopped = "deadline"
            stop.set()
            with lock:
                errors.append(f"deadline: {cfg.deadline_s}s exceeded; stop requested")
            grace = time.perf_counter() + SHUTDOWN_GRACE_S
            for t in threads:
                t.join(max(0.0, grace - time.perf_counter()))
            stuck = sum(t.is_alive() for t in threads)
            if stuck:
                with lock:
                    errors.append(f"shutdown: {stuck} worker thread(s) still blocked after grace")
        elif errors:
            stopped = "worker_error"
        stop_sampler.set()
        sample.join(timeout=5)
        elapsed = time.perf_counter() - t0
        try:
            with pool.connection() as c:
                invariants = _invariants(
                    c,
                    run_ids,
                    cfg,
                    recorded,
                    duplicates,
                    errors,
                    max_inflight,
                    db_max_running,
                    rows,
                )
                env = environment(c, db_info)
        except Exception as exc:  # noqa: BLE001 - keep the evidence gathered so far, fail loudly
            msg = f"reporting: {type(exc).__name__}: {exc}"
            errors.append(msg)
            invariants = {"reporting_database": {"ok": False, "error": msg}}
            env = environment(None, db_info)
            if stopped == "complete":
                stopped = "reporting_failed"
        return _report(
            cfg, env, rows, invariants, elapsed, empty_polls, none_while_queued, errors, run_ids,
            stopped,
        )  # fmt: skip
    finally:
        pool.close(timeout=SHUTDOWN_GRACE_S)


def _invariants(
    c: Conn,
    run_ids: list[str],
    cfg: Config,
    recorded: Counter[str],
    duplicates: int,
    errors: list[str],
    max_inflight: Counter[str],
    db_max_running: Counter[str],
    rows: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    def one(sql: str) -> dict[str, Any]:
        row = c.execute(sql, (run_ids,)).fetchone()
        assert row is not None
        return dict(row)

    status = {
        r["status"]: r["n"]
        for r in c.execute(
            "SELECT status, count(*) AS n FROM trials WHERE run_id = ANY(%s) GROUP BY status",
            (run_ids,),
        )
    }
    total = sum(status.values())
    pending = status.get("queued", 0) + status.get("running", 0)
    mine = "trial_id IN (SELECT trial_id FROM trials WHERE run_id = ANY(%s))"
    results = one(f"SELECT count(*) AS n FROM results WHERE {mine}")["n"]
    attempts = one(
        "SELECT count(*) AS n, count(*) FILTER (WHERE status='running') AS open"
        f" FROM attempts WHERE {mine}"
    )
    attempt_sum = one(
        "SELECT coalesce(sum(attempt_count),0)::int AS s, coalesce(max(attempt_count),0) AS m"
        " FROM trials WHERE run_id = ANY(%s)"
    )
    arts = one("SELECT count(*) AS n FROM artifacts WHERE run_id = ANY(%s)")["n"]
    from proving_ground import artifact_lifecycle as al

    drift = max((abs(al.usage_drift(c, r)) for r in run_ids), default=0)
    completed = status.get("completed", 0)
    checks = {
        "trial_count": (total == cfg.trials, {"expected": cfg.trials, "found": total}),
        "none_pending": (pending == 0, {"queued_or_running": pending}),
        "only_expected_terminal_states": (
            set(status) <= {"completed", "infra_error"},
            {"by_status": status},
        ),
        "one_result_per_completed_trial": (
            results == completed == len(recorded) and all(v == 1 for v in recorded.values()),
            {"results": results, "completed": completed, "recorded_once": len(recorded)},
        ),
        "no_duplicate_completions": (duplicates == 0, {"duplicate_returns": duplicates}),
        "attempts_match_claims": (
            attempts["n"] == attempt_sum["s"] == len(rows),
            {
                "attempt_rows": attempts["n"],
                "sum_attempt_count": attempt_sum["s"],
                "claims": len(rows),
            },  # fmt: skip
        ),
        "attempts_within_max": (
            attempt_sum["m"] <= cfg.max_attempts,
            {"max_attempt_count": attempt_sum["m"], "limit": cfg.max_attempts},
        ),
        "no_open_attempts": (attempts["open"] == 0, {"open": attempts["open"]}),
        "run_concurrency_cap_client": (
            all(v <= cfg.concurrency for v in max_inflight.values()),
            {"max_inflight_per_run": dict(max_inflight), "cap": cfg.concurrency},
        ),
        "run_concurrency_cap_db_sampled": (
            all(v <= cfg.concurrency for v in db_max_running.values()),
            {"max_running_per_run_sampled_50ms": dict(db_max_running), "cap": cfg.concurrency},
        ),
        "artifact_rows_and_counters": (
            arts == completed and drift == 0,
            {"artifact_rows": arts, "completed": completed, "counter_drift_bytes": drift},
        ),
        "no_worker_errors": (not errors, {"errors": errors[:5], "n": len(errors)}),
    }
    return {k: {"ok": bool(ok), **detail} for k, (ok, detail) in checks.items()}


def _report(
    cfg: Config,
    env: dict[str, Any],
    rows: list[dict[str, Any]],
    invariants: dict[str, dict[str, Any]],
    elapsed: float,
    empty_polls: int,
    none_while_queued: int,
    errors: list[str],
    run_ids: list[str],
    stopped: str,
) -> dict[str, Any]:
    first = sorted((r for r in rows if r["attempt_no"] == 1), key=lambda r: r["claim_return_s"])
    measured = first[cfg.warmup :]
    # window: first measured claim to the last completion
    win_start = measured[0]["claim_return_s"] if measured else 0.0
    last = max((r["finished_s"] for r in rows), default=0.0)
    measured_ids = {r["trial_id"] for r in measured}
    done = [r for r in rows if r["trial_id"] in measured_ids and r["outcome"] == "completed"]
    window = max(last - win_start, 1e-9)
    all_claim = [r["claim_ms"] for r in rows]
    return {
        "schema": SCHEMA,
        "label": LABEL,
        "generated_at": datetime.now(UTC).isoformat(),
        "config": asdict(cfg),
        "environment": env,
        "workload": {
            "tasks_per_seed": TASKS_PER_SEED,
            "runs": len(run_ids),
            "trials": cfg.trials,
            "result_kind": "fixture only: mock score, no sandbox, no model, no scorer",
        },
        "summary": {
            "elapsed_total_s": elapsed,
            "claims": len(rows),
            "warmup_trials_excluded": min(cfg.warmup, len(first)),
            "measured_trials": len(measured),
            "measured_window_s": window,
            "throughput_trials_per_s_measured": len(done) / window,
            "throughput_trials_per_s_overall": cfg.trials / elapsed if elapsed else None,
            "schedule_to_start_ms": summarize([r["claim_return_s"] * 1000 for r in measured]),
            "claim_call_ms": summarize([r["claim_ms"] for r in rows[cfg.warmup :]] or all_claim),
            "finish_call_ms": summarize([r["finish_ms"] for r in rows[cfg.warmup :]]),
            "empty_polls": empty_polls,
            "claim_none_while_queued": none_while_queued,
            "worker_errors": len(errors),
            "retries_injected": sum(1 for r in rows if r["outcome"] == "infra_retry"),
        },
        "stop_reason": stopped,  # complete | worker_error | deadline | reporting_failed
        "errors": errors,
        "invariants": invariants,
        "all_invariants_ok": all(v["ok"] for v in invariants.values()) and stopped == "complete",
        "attempts": rows,
    }


def write_outputs(report: dict[str, Any], out: Path, tag: str) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    raw = out / f"{tag}.raw.json"
    raw.write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    csv_path = out / f"{tag}.attempts.csv"
    fields = list(report["attempts"][0]) if report["attempts"] else ["trial_id"]
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(report["attempts"])
    return [raw, csv_path]


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=LABEL)
    d = Config()
    p.add_argument("--trials", type=int, default=d.trials)
    p.add_argument("--runs", type=int, default=d.runs)
    p.add_argument("--workers", type=int, default=d.workers)
    p.add_argument("--concurrency", type=int, default=d.concurrency, help="declared per-run cap")
    p.add_argument("--max-attempts", type=int, default=d.max_attempts)
    p.add_argument("--seed", type=int, default=d.seed)
    p.add_argument("--warmup", type=int, default=d.warmup)
    p.add_argument("--retry-rate", type=float, default=d.retry_rate)
    p.add_argument("--work-ms", type=float, default=d.work_ms)
    p.add_argument("--deadline-s", type=float, default=d.deadline_s, help="overall time bound")
    p.add_argument("--db-timeout-s", type=float, default=d.db_timeout_s, help="per DB call bound")
    p.add_argument("--repeat", type=int, default=1, help="fresh database per repetition")
    p.add_argument("--out", type=Path, default=Path("artifacts/benchmarks"))
    p.add_argument("--admin-url", default=None, help="server to create a fresh database on")
    a = p.parse_args(argv)
    cfg = Config(
        a.trials, a.runs, a.workers, a.concurrency, a.max_attempts, a.seed, a.warmup,
        a.retry_rate, a.work_ms, deadline_s=a.deadline_s, db_timeout_s=a.db_timeout_s,
    )  # fmt: skip
    try:
        cfg.validate()
        if not 1 <= a.repeat <= 20:
            raise ValueError("repeat must be 1..20")
    except ValueError as exc:
        print(f"invalid configuration: {exc}", file=sys.stderr)
        return 2
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    bad = 0
    for i in range(a.repeat):
        try:
            with isolated_database(a.admin_url) as (url, info):
                report = run_benchmark(url, cfg, info)
        except Exception as exc:  # noqa: BLE001 - setup/teardown failure: no report exists
            print(f"benchmark failed before a report: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        tag = f"queue-{stamp}-w{cfg.workers}-r{cfg.runs}-t{cfg.trials}-rep{i + 1}"
        paths = write_outputs(report, a.out, tag)
        s = report["summary"]
        st = s["schedule_to_start_ms"]
        stats = (
            f"start p50/p95/p99 = {st['p50']:.0f}/{st['p95']:.0f}/{st['p99']:.0f} ms"
            if st["n"]
            else "no measured samples"
        )
        print(
            f"{tag}: {s['throughput_trials_per_s_measured']:.1f} trials/s measured, {stats}, "
            f"invariants {'OK' if report['all_invariants_ok'] else 'FAILED'} "
            f"(stop: {report['stop_reason']}) -> {paths[0]}"
        )
        for err in report["errors"]:
            print(f"  error: {err}", file=sys.stderr)
        bad += 0 if report["all_invariants_ok"] else 1
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
