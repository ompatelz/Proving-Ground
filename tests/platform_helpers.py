import json
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import uvicorn

from proving_ground import registry
from proving_ground import synthetic_suite as syn

BASE_AGENT = {"image": "python:3.12-slim", "model": syn.MODEL, "source_revision": "test"}


def make_run(
    conn: Any,
    *,
    config: dict[str, Any] | None = None,
    adapter: str = "mock",
    request_id: str = "r1",
    seeds: list[int] | None = None,
    **run_kwargs: Any,
) -> dict[str, Any]:
    registry.import_suite(conn, syn.import_body())
    agent = registry.register_agent(
        conn,
        {
            "name": f"a-{request_id}",
            "version": "1",
            "adapter": adapter,
            **BASE_AGENT,
            "config": {"patches": syn.gold_patches()} if config is None else config,
        },
    )
    return registry.create_run(
        conn,
        {
            "client_request_id": request_id,
            "agent": {"agent_id": agent["agent_id"]},
            "suite": {"suite_id": "synthetic", "version": "synthetic-v1"},
            "seeds": seeds or [0],
            "scorer_version": "scorer-test",
            "analysis_version": "analysis-test",
            **run_kwargs,
        },
    )


def dumps(x: Any) -> str:
    return json.dumps(x, default=str)


@contextmanager
def run_server(app: Any, host: str = "127.0.0.1") -> Iterator[str]:
    """Serve an ASGI app on a free port in a thread; yields its base URL."""
    with socket.socket() as s:
        s.bind((host, 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    try:
        yield f"http://{host}:{port}"
    finally:
        server.should_exit = True
        thread.join(10)
