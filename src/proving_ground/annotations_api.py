"""HTTP side of failure annotations. The core API wires it with one call at the end of
``create_app``: ``annotations_api.register(app, pool, reader, writer)``. Reads need the read (or
write) token; creating labels or calibrations needs the write token."""

from typing import Any

from fastapi import Body, Depends, FastAPI, Query, Response
from fastapi.responses import JSONResponse
from psycopg_pool import ConnectionPool

from proving_ground import annotations as an
from proving_ground.db import Conn

JSONBody = Body(...)


def register(app: FastAPI, pool: ConnectionPool[Conn], reader: Any, writer: Any) -> None:
    @app.exception_handler(an.AnnotationError)
    async def _bad(_: Any, exc: an.AnnotationError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(an.Conflict)
    async def _conflict(_: Any, exc: an.Conflict) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.post("/v1/annotations", dependencies=[Depends(writer)])
    def annotate(response: Response, body: dict[str, Any] = JSONBody) -> dict[str, Any]:
        with pool.connection() as conn:
            out = an.annotate(conn, body)
        response.status_code = 201 if out["created"] else 200
        return out

    @app.get("/v1/annotations", dependencies=[Depends(reader)])
    def list_annotations(
        trial_id: str | None = None,
        labelset_id: str | None = None,
        limit: int = Query(50, ge=1, le=an.MAX_ITEMS),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        with pool.connection() as conn:
            rows = an.list_annotations(
                conn, trial_id=trial_id, labelset_id=labelset_id, limit=limit, offset=offset
            )
        return {"schema_version": 1, "annotations": rows}

    @app.get("/v1/annotations/labelsets", dependencies=[Depends(reader)])
    def list_labelsets(
        limit: int = Query(50, ge=1, le=an.MAX_ITEMS), offset: int = Query(0, ge=0)
    ) -> dict[str, Any]:
        with pool.connection() as conn:
            return {"schema_version": 1, "labelsets": an.list_labelsets(conn, limit, offset)}

    @app.get("/v1/annotations/labelsets/{labelset_id}", dependencies=[Depends(reader)])
    def get_labelset(labelset_id: str) -> dict[str, Any]:
        with pool.connection() as conn:
            return {"schema_version": 1, **an.get_labelset(conn, labelset_id)}

    @app.post("/v1/annotations/calibrations", dependencies=[Depends(writer)])
    def create_calibration(response: Response, body: dict[str, Any] = JSONBody) -> dict[str, Any]:
        with pool.connection() as conn:
            out = an.create_calibration(conn, body)
        response.status_code = 201 if out.pop("created") else 200
        return out

    @app.get("/v1/annotations/calibrations", dependencies=[Depends(reader)])
    def list_calibrations(
        limit: int = Query(50, ge=1, le=an.MAX_ITEMS), offset: int = Query(0, ge=0)
    ) -> dict[str, Any]:
        with pool.connection() as conn:
            return {"schema_version": 1, "calibrations": an.list_calibrations(conn, limit, offset)}

    @app.get("/v1/annotations/calibrations/{calibration_id}", dependencies=[Depends(reader)])
    def get_calibration(calibration_id: str) -> dict[str, Any]:
        with pool.connection() as conn:
            return an.get_calibration(conn, calibration_id)
