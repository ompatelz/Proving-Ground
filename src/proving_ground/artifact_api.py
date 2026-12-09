"""HTTP side of the artifact lifecycle. The core API wires this in with two calls:
``artifact_http_response`` inside its artifact endpoint, ``register`` at the end of ``create_app``.
Authorization comes only from the dependencies the core passes in (its verified bearer tokens)."""

import re
from datetime import datetime
from typing import Any

from fastapi import Body, Depends, FastAPI, Response
from fastapi.responses import JSONResponse
from psycopg_pool import ConnectionPool

from proving_ground import artifact_lifecycle as al
from proving_ground.db import Conn

JSONBody = Body(...)
DIGEST_RE = re.compile(r"[0-9a-f]{64}")
API_ACTOR = al.Actor("api", can_write=True)  # only ever used behind the writer dependency


def artifact_http_response(conn: Conn, trial_id: str, kind: str) -> Response:
    """200 octet-stream with the payload, 410 JSON metadata when the payload is gone, KeyError
    (the API maps it to 404) when no such artifact was ever recorded."""
    art = al.read_artifact(conn, trial_id, kind)
    if art.content is None:
        return JSONResponse(
            {
                "detail": "artifact payload is not available",
                "kind": art.kind,
                "attempt_no": art.attempt_no,
                "state": art.state,
                "reason": art.reason,
                "sha256": art.sha256,
                "size": art.size,
                "essential": art.essential,
            },
            status_code=410,
        )
    return Response(
        art.content,
        media_type="application/octet-stream",
        headers={
            "X-Content-SHA256": art.sha256,
            "Content-Disposition": f'attachment; filename="{kind}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


def _policy(body: dict[str, Any]) -> al.PrunePolicy:
    allowed = {"cutoff", "kinds", "run_id", "limit", "allow_essential"}
    if set(body) - allowed - {"reason", "digest"} or "cutoff" not in body:
        raise al.LifecycleError(f"prune body takes {sorted(allowed)} plus reason and digest")
    try:
        cutoff = datetime.fromisoformat(body["cutoff"])
    except (TypeError, ValueError):
        raise al.LifecycleError("cutoff must be an ISO-8601 timestamp with a timezone") from None
    kw: dict[str, Any] = {k: body[k] for k in ("run_id", "limit", "allow_essential") if k in body}
    if "kinds" in body:
        if not isinstance(body["kinds"], list):
            raise al.LifecycleError("kinds must be a list")
        kw["kinds"] = tuple(body["kinds"])
    return al.PrunePolicy(cutoff, **kw)


def register(app: FastAPI, pool: ConnectionPool[Conn], reader: Any, writer: Any) -> None:
    @app.exception_handler(al.LifecycleError)
    async def _bad(_: Any, exc: al.LifecycleError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(al.NotAuthorized)
    async def _forbidden(_: Any, exc: al.NotAuthorized) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.exception_handler(al.PlanChanged)
    async def _changed(_: Any, exc: al.PlanChanged) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.get("/v1/artifacts/usage", dependencies=[Depends(reader)])
    def artifact_usage(run_id: str | None = None, trial_id: str | None = None) -> dict[str, Any]:
        with pool.connection() as conn:
            policy_id, quota = al.get_quota_policy(conn)
            return {
                "schema_version": 1,
                "usage": al.usage(conn, run_id=run_id, trial_id=trial_id),
                "quota": {"policy_id": policy_id, **quota.__dict__},
            }

    @app.put("/v1/artifacts/quota", dependencies=[Depends(writer)])
    def set_quota(body: dict[str, Any] = JSONBody) -> dict[str, Any]:
        fields = {"max_artifact_bytes", "max_trial_bytes", "max_run_bytes", "max_total_bytes"}
        if set(body) != fields:
            raise al.LifecycleError(f"quota takes exactly {sorted(fields)}")
        quota = al.QuotaPolicy(**body)
        with pool.connection() as conn:
            return {"schema_version": 1, "policy_id": al.set_quota_policy(conn, API_ACTOR, quota)}

    @app.post("/v1/artifacts/prune/preview", dependencies=[Depends(reader)])
    def prune_preview(body: dict[str, Any] = JSONBody) -> dict[str, Any]:
        with pool.connection() as conn:
            plan = al.plan_prune(conn, _policy(body))
        return {
            "schema_version": 1,
            "digest": plan.digest,
            "more": plan.more,
            "total_bytes": plan.total_bytes,
            "candidates": list(plan.candidates),
        }

    @app.post("/v1/artifacts/prune", dependencies=[Depends(writer)])
    def prune(body: dict[str, Any] = JSONBody) -> dict[str, Any]:
        digest = body.get(
            "digest"
        )  # public contract: deletion must be confirmed by a preview digest
        if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
            raise al.LifecycleError("digest (64 lowercase hex, from /prune/preview) is required")
        policy = _policy(body)
        with pool.connection() as conn:
            reason: Any = body.get("reason")
            res = al.execute_prune(conn, API_ACTOR, policy, reason, digest)
        return {
            "schema_version": 1,
            "prune_id": res.prune_id,
            "artifacts_pruned": res.artifacts_pruned,
            "bytes_freed": res.bytes_freed,
            "more": res.more,
            "digest": res.digest,
        }
