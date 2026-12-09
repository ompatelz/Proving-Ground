"""PostgreSQL access and a minimal forward-only SQL migrator."""

import hashlib
import os
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import resources
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

Conn = psycopg.Connection[dict[str, Any]]
DEFAULT_URL = "postgresql://pg:pg@localhost:5432/pg"


def database_url() -> str:
    return os.environ.get("PG_DATABASE_URL", DEFAULT_URL)


def connect(url: str | None = None) -> Conn:
    return psycopg.connect(url or database_url(), row_factory=dict_row, autocommit=False)


def make_pool(url: str | None = None, max_size: int = 10) -> ConnectionPool[Conn]:
    pool: ConnectionPool[Conn] = ConnectionPool(
        url or database_url(),
        min_size=1,
        max_size=max_size,
        kwargs={"row_factory": dict_row},
        open=True,
    )
    return pool


@contextmanager
def tx(pool: ConnectionPool[Conn]) -> Iterator[Conn]:
    with pool.connection() as conn:  # commits on success, rolls back on error
        yield conn


def migrate(url: str | None = None) -> list[int]:
    """Apply pending migrations under an advisory lock; verify applied checksums."""
    applied: list[int] = []
    files = sorted(
        (
            f
            for f in resources.files("proving_ground.migrations").iterdir()
            if f.name.endswith(".sql")
        ),
        key=lambda f: f.name,
    )
    with connect(url) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(727001)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations (version int PRIMARY KEY,"
            " checksum text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {
            r["version"]: r["checksum"] for r in conn.execute("SELECT * FROM schema_migrations")
        }
        for f in files:
            version = int(f.name.split("_", 1)[0])
            sql = f.read_text(encoding="utf-8")
            digest = hashlib.sha256(sql.encode()).hexdigest()
            if version in done:
                if done[version] != digest:
                    raise RuntimeError(f"Migration {f.name} was modified after being applied")
                continue
            conn.execute(sql)
            conn.execute(
                "INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)",
                (version, digest),
            )
            applied.append(version)
    return applied


def emit(conn: Conn, run_id: str, trial_id: str | None, kind: str, **payload: object) -> None:
    from psycopg.types.json import Jsonb

    conn.execute(
        "INSERT INTO events (run_id, trial_id, kind, payload) VALUES (%s, %s, %s, %s)",
        (run_id, trial_id, kind, Jsonb(payload)),
    )


def deployment_id(conn: Conn) -> str:
    """Short id of this database cluster+name; labels sandboxes so platforms never touch each other's."""
    row = conn.execute(
        "SELECT system_identifier::text AS sid, current_database() AS db FROM pg_control_system()"
    ).fetchone()
    assert row is not None
    return hashlib.sha256(f"{row['sid']}/{row['db']}".encode()).hexdigest()[:12]
