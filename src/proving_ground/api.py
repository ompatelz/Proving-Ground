"""Versioned REST API (``/v1``). Authenticated with bearer tokens; the API process never runs
task code, fetches URLs or reads host paths -- it only validates and records."""

import hmac
import json
import os
import re
import time
from collections.abc import Callable, Iterator
from typing import Any

import psycopg
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse, Response, StreamingResponse
from psycopg_pool import ConnectionPool

from proving_ground import binding, comparisons, leases, registry, views
from proving_ground.db import Conn, make_pool

JSONBody = Body(...)


def _plain(value: Any) -> dict[str, Any]:
    """Round-trip through JSON so datetimes/Decimals become plain JSON types."""
    out: dict[str, Any] = json.loads(json.dumps(value, default=str))
    return out


def _once_more(fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Concurrent identical requests race on a unique key; the loser re-runs and then sees the
    winner's committed row (idempotent 200, or a clean 409) instead of a 500."""
    try:
        return fn()
    except psycopg.errors.UniqueViolation:
        return fn()


def create_app(
    pool: ConnectionPool[Conn], write_token: str, read_token: str | None = None
) -> FastAPI:
    if not write_token or len(write_token) < 8:
        raise ValueError("a write token of at least 8 characters is required")
    app = FastAPI(title="Proving Ground", version="1")

    def _who(authorization: str | None) -> str:
        presented = (authorization or "").removeprefix("Bearer ").strip()
        if presented and hmac.compare_digest(presented, write_token):
            return "write"
        if read_token and presented and hmac.compare_digest(presented, read_token):
            return "read"
        raise HTTPException(401, "missing or invalid bearer token")

    def reader(authorization: str | None = Header(default=None)) -> None:
        _who(authorization)

    def writer(authorization: str | None = Header(default=None)) -> None:
        if _who(authorization) != "write":
            raise HTTPException(403, "read-only token")

    @app.exception_handler(registry.RegistryError)
    async def _bad(_: Any, exc: registry.RegistryError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(registry.Conflict)
    async def _conflict(_: Any, exc: registry.Conflict) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(NotImplementedError)
    async def _unavailable(_: Any, exc: NotImplementedError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=501)

    @app.exception_handler(KeyError)
    async def _missing(_: Any, exc: KeyError) -> JSONResponse:
        return JSONResponse(
            {"detail": f"{exc.args[0] if exc.args else 'resource'} not found"}, status_code=404
        )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        with pool.connection() as conn:
            conn.execute("SELECT 1")
        return {"status": "ok"}

    @app.post("/v1/suites/import", dependencies=[Depends(writer)])
    def import_suite(response: Response, body: dict[str, Any] = JSONBody) -> dict[str, Any]:
        def work() -> dict[str, Any]:
            with pool.connection() as conn:
                return registry.import_suite(conn, body)

        out = _once_more(work)
        response.status_code = 201 if out["created"] else 200
        return out

    @app.get("/v1/suites", dependencies=[Depends(reader)])
    def list_suites(
        limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)
    ) -> dict[str, Any]:
        with pool.connection() as conn:
            return {"schema_version": 1, "suites": registry.list_suites(conn, limit, offset)}

    @app.post("/v1/suites/bind", dependencies=[Depends(writer)])
    def bind_suite(
        response: Response,
        body: dict[str, Any] = JSONBody,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        who = _who(authorization)

        def work() -> dict[str, Any]:
            with pool.connection() as conn:
                return binding.bind_suite(conn, body, who)

        out = _once_more(work)
        response.status_code = 201 if out["created"] else 200
        return _plain(out)

    @app.get("/v1/bound-suites/{suite_id}", dependencies=[Depends(reader)])
    def get_bound_suite(suite_id: str, version: str | None = None) -> dict[str, Any]:
        with pool.connection() as conn:
            return _plain(binding.bound_view(conn, suite_id, version))

    @app.post("/v1/suites/controls", dependencies=[Depends(writer)])
    def suite_controls(
        body: dict[str, Any] = JSONBody, authorization: str | None = Header(default=None)
    ) -> dict[str, Any]:
        who = _who(authorization)
        with pool.connection() as conn:
            return binding.record_controls(conn, body, who)

    @app.get("/v1/suites/{suite_id}", dependencies=[Depends(reader)])
    def get_suite(suite_id: str, version: str | None = None) -> dict[str, Any]:
        with pool.connection() as conn:
            return registry.suite_view(conn, suite_id, version)

    @app.post("/v1/agents", dependencies=[Depends(writer)])
    def register_agent(response: Response, body: dict[str, Any] = JSONBody) -> dict[str, Any]:
        def work() -> dict[str, Any]:
            with pool.connection() as conn:
                return registry.register_agent(conn, body)

        out = _once_more(work)
        response.status_code = 201 if out["created"] else 200
        return out

    @app.get("/v1/agents", dependencies=[Depends(reader)])
    def list_agents(
        limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)
    ) -> dict[str, Any]:
        with pool.connection() as conn:
            return {"schema_version": 1, "agents": registry.list_agents(conn, limit, offset)}

    @app.get("/v1/agents/{agent_id}", dependencies=[Depends(reader)])
    def get_agent(agent_id: str) -> dict[str, Any]:
        with pool.connection() as conn:
            return registry.agent_view(conn, agent_id)

    @app.post("/v1/runs", dependencies=[Depends(writer)])
    def create_run(response: Response, body: dict[str, Any] = JSONBody) -> dict[str, Any]:
        def work() -> dict[str, Any]:
            with pool.connection() as conn:
                return registry.create_run(conn, body)

        out = _once_more(work)
        response.status_code = 201 if out["created"] else 200
        return out

    @app.get("/v1/runs", dependencies=[Depends(reader)])
    def list_runs(
        limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)
    ) -> dict[str, Any]:
        with pool.connection() as conn:
            return {"schema_version": 1, "runs": views.list_runs(conn, limit, offset)}

    @app.get("/v1/runs/{run_id}", dependencies=[Depends(reader)])
    def get_run(run_id: str) -> dict[str, Any]:
        with pool.connection() as conn:
            return registry.run_view(conn, run_id)

    @app.post("/v1/runs/{run_id}/cancel", dependencies=[Depends(writer)])
    def cancel(run_id: str) -> dict[str, Any]:
        with pool.connection() as conn:
            n = leases.cancel_run(conn, run_id)
            return registry.run_view(conn, run_id) | {"cancelled_queued": n}

    @app.get("/v1/runs/{run_id}/trials", dependencies=[Depends(reader)])
    def trials(
        run_id: str, limit: int = Query(1000, ge=1, le=5000), offset: int = Query(0, ge=0)
    ) -> dict[str, Any]:
        with pool.connection() as conn:
            registry.run_view(conn, run_id)
            return {
                "schema_version": 1,
                "run_id": run_id,
                "trials": views.trial_rows(conn, run_id, limit, offset),
            }

    @app.get("/v1/runs/{run_id}/results", dependencies=[Depends(reader)])
    def results(run_id: str) -> dict[str, Any]:
        with pool.connection() as conn:
            return views.results_export(conn, run_id)

    @app.get("/v1/runs/{run_id}/flakiness", dependencies=[Depends(reader)])
    def flakiness(run_id: str, confidence: float = Query(0.95, gt=0, lt=1)) -> dict[str, Any]:
        with pool.connection() as conn:
            registry.run_view(conn, run_id)  # 404 for unknown runs
            return _plain(comparisons.flakiness_view(conn, run_id, confidence))

    @app.get("/v1/trials/{trial_id}", dependencies=[Depends(reader)])
    def get_trial(trial_id: str) -> dict[str, Any]:
        with pool.connection() as conn:
            return _plain(views.trial_detail(conn, trial_id))

    @app.post("/v1/policies", dependencies=[Depends(writer)])
    def register_policy(response: Response, body: dict[str, Any] = JSONBody) -> dict[str, Any]:
        def work() -> dict[str, Any]:
            with pool.connection() as conn:
                return comparisons.register_policy(conn, body)

        out = _once_more(work)
        response.status_code = 201 if out["created"] else 200
        return out

    @app.get("/v1/policies", dependencies=[Depends(reader)])
    def list_policies(
        limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)
    ) -> dict[str, Any]:
        with pool.connection() as conn:
            return {"schema_version": 1, "policies": comparisons.list_policies(conn, limit, offset)}

    @app.get("/v1/policies/{policy_id}", dependencies=[Depends(reader)])
    def get_policy(policy_id: str) -> dict[str, Any]:
        with pool.connection() as conn:
            return _plain(comparisons.policy_view(conn, policy_id))

    @app.post("/v1/comparisons", dependencies=[Depends(writer)])
    def create_comparison(response: Response, body: dict[str, Any] = JSONBody) -> dict[str, Any]:
        def work() -> dict[str, Any]:
            with pool.connection() as conn:
                return comparisons.create_comparison(conn, body)

        out = _once_more(work)
        response.status_code = 201 if out.pop("created") else 200
        return _plain(out)

    @app.get("/v1/comparisons", dependencies=[Depends(reader)])
    def list_comparisons(
        limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)
    ) -> dict[str, Any]:
        with pool.connection() as conn:
            return {
                "schema_version": 1,
                "comparisons": comparisons.list_comparisons(conn, limit, offset),
            }

    @app.get("/v1/comparisons/{comparison_id}", dependencies=[Depends(reader)])
    def get_comparison(comparison_id: str) -> dict[str, Any]:
        with pool.connection() as conn:
            return _plain(comparisons.comparison_view(conn, comparison_id))

    @app.post("/v1/gates/check", dependencies=[Depends(writer)])
    def gate_check(body: dict[str, Any] = JSONBody) -> dict[str, Any]:
        with pool.connection() as conn:
            return _plain(comparisons.check_gate(conn, body))

    @app.get("/v1/trials/{trial_id}/artifacts/{kind}", dependencies=[Depends(reader)])
    def artifact(trial_id: str, kind: str) -> Response:
        if not re.fullmatch(r"[a-z_]{1,32}", kind):
            raise KeyError("artifact")
        with pool.connection() as conn:
            row = conn.execute(
                "SELECT content, sha256 FROM artifacts WHERE trial_id=%s AND kind=%s"
                " ORDER BY attempt_no DESC LIMIT 1",
                (trial_id, kind),
            ).fetchone()
        if row is None:
            raise KeyError("artifact")
        # Served as an attachment with a fixed type: agent-produced bytes are never rendered.
        return Response(
            bytes(row["content"]),
            media_type="application/octet-stream",
            headers={
                "X-Content-SHA256": row["sha256"],
                "Content-Disposition": f'attachment; filename="{kind}"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/v1/runs/{run_id}/events", dependencies=[Depends(reader)])
    def events(
        run_id: str,
        after: int = Query(0, ge=0),
        follow: bool = True,
        max_seconds: int = Query(60, ge=1, le=600),
    ) -> StreamingResponse:
        with pool.connection() as conn:
            registry.run_view(conn, run_id)

        def stream() -> Iterator[str]:
            cursor, deadline = after, time.monotonic() + max_seconds
            while True:
                with pool.connection() as conn:
                    rows = conn.execute(
                        "SELECT event_id, trial_id, kind, payload, created_at FROM events"
                        " WHERE run_id=%s AND event_id>%s ORDER BY event_id LIMIT 500",
                        (run_id, cursor),
                    ).fetchall()
                    status = registry.run_view(conn, run_id)["status"]
                for row in rows:
                    cursor = row["event_id"]
                    yield f"id: {cursor}\nevent: {row['kind']}\ndata: {json.dumps(row, default=str)}\n\n"
                if (
                    not follow
                    or (not rows and status in ("completed", "failed", "cancelled"))
                    or time.monotonic() > deadline
                ):
                    yield f"event: end\ndata: {json.dumps({'status': status, 'cursor': cursor})}\n\n"
                    return
                if not rows:
                    time.sleep(0.3)

        return StreamingResponse(stream(), media_type="text/event-stream")

    return app


def app_from_env() -> FastAPI:
    token = os.environ.get("PG_API_TOKEN", "")
    if not token:
        raise SystemExit("PG_API_TOKEN is required")
    return create_app(make_pool(), token, os.environ.get("PG_READ_TOKEN") or None)
