"""Shared fixtures: a real PostgreSQL (Docker) per test session, a fresh database per test."""

import os
import subprocess
import time
import uuid
from collections.abc import Iterator

import psycopg
import pytest

from proving_ground.db import make_pool, migrate

PLATFORM = os.environ.get("PG_PLATFORM_TESTS") == "1" or bool(
    os.environ.get("PG_TEST_DATABASE_URL")
)
requires_platform = pytest.mark.skipif(
    not PLATFORM, reason="opt-in: PG_PLATFORM_TESTS=1 (needs Docker)"
)


@pytest.fixture(scope="session")
def pg_admin_url() -> Iterator[str]:
    if os.environ.get("PG_TEST_DATABASE_URL"):
        yield os.environ["PG_TEST_DATABASE_URL"]
        return
    name = f"pg-test-db-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "-e",
            "POSTGRES_PASSWORD=pg",
            "-e",
            "POSTGRES_USER=pg",
            "-p",
            "127.0.0.1::5432",
            "--pull=never",
            "postgres:17-alpine",
        ],
        check=True,
        capture_output=True,
    )
    try:
        out = subprocess.run(
            ["docker", "port", name, "5432/tcp"], capture_output=True, text=True, check=True
        )
        port = out.stdout.strip().splitlines()[0].rsplit(":", 1)[1]
        url = f"postgresql://pg:pg@127.0.0.1:{port}/postgres"
        for _ in range(60):
            try:
                psycopg.connect(url, connect_timeout=2).close()
                break
            except psycopg.OperationalError:
                time.sleep(1)
        else:
            raise RuntimeError("postgres did not become ready")
        yield url
    finally:
        # -v: also remove this container's anonymous data volume (plain rm -f leaks it)
        subprocess.run(["docker", "rm", "-fv", name], capture_output=True, check=False)


@pytest.fixture
def db_url(pg_admin_url: str) -> str:
    name = f"t_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(pg_admin_url, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
    url = pg_admin_url.rsplit("/", 1)[0] + "/" + name
    migrate(url)
    return url


@pytest.fixture
def pool(db_url: str) -> Iterator[object]:
    p = make_pool(db_url, max_size=20)
    yield p
    p.close()
