"""Budget proxy: the only network destination of an agent sandbox.

Agents authenticate with a short-lived, trial-scoped token (see budget.py). The provider API key
exists only in this process's environment. Providers: ``cassette`` (deterministic replay, no
spend, the default) and ``openai_compatible`` (real spend, refused unless an explicit global cap
is configured). Prompts and completions are never stored; only usage and a request hash are.
"""

import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from psycopg_pool import ConnectionPool
from starlette.concurrency import run_in_threadpool

from proving_ground import budget
from proving_ground.contracts import fingerprint
from proving_ground.db import Conn

MAX_BODY = 256_000


@dataclass
class ProxyConfig:
    provider: str = "cassette"  # cassette | openai_compatible
    models: tuple[str, ...] = ("mock-model",)
    max_request_tokens: int = 1024
    price_in: float = 3.0  # USD per million tokens == micro-USD per token
    price_out: float = 15.0
    pricing_table: str = "mock-synthetic-2026-12-09"
    cassette: dict[str, Any] = field(default_factory=dict)
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    global_cap_micro: int | None = None
    transport: httpx.BaseTransport | None = None  # test hook for the upstream


def cassette_key(model: str, messages: list[dict[str, str]]) -> str:
    return fingerprint({"model": model, "messages": messages})


def load_config_from_env() -> ProxyConfig:
    env = os.environ
    cfg = ProxyConfig(
        provider=env.get("PG_PROVIDER", "cassette"),
        models=tuple(m for m in env.get("PG_PROVIDER_MODELS", "mock-model").split(",") if m),
        max_request_tokens=int(env.get("PG_MAX_REQUEST_TOKENS", "1024")),
        price_in=float(env.get("PG_PRICE_IN_USD_PER_MTOK", "3")),
        price_out=float(env.get("PG_PRICE_OUT_USD_PER_MTOK", "15")),
        pricing_table=env.get("PG_PRICING_TABLE", "mock-synthetic-2026-12-09"),
        base_url=env.get("PG_PROVIDER_BASE_URL", ""),
        api_key=env.get("PG_PROVIDER_API_KEY", ""),
    )
    if cfg.provider == "cassette":
        path = env.get("PG_CASSETTE")
        if path:
            cfg.cassette = json.loads(Path(path).read_text(encoding="utf-8"))
    elif cfg.provider == "openai_compatible":
        cap = int(env.get("PG_REAL_SPEND_CAP_MICRO_USD", "0"))
        if cap <= 0 or not cfg.base_url or not cfg.api_key:
            raise SystemExit(
                "real provider needs PG_PROVIDER_BASE_URL, PG_PROVIDER_API_KEY and an explicit "
                "PG_REAL_SPEND_CAP_MICRO_USD > 0"
            )
        cfg.global_cap_micro = cap
    else:
        raise SystemExit(f"unknown provider {cfg.provider}")
    return cfg


def _cost(cfg: ProxyConfig, tin: int, tout: int) -> int:
    return math.ceil(tin * cfg.price_in + tout * cfg.price_out)


def _upstream(
    cfg: ProxyConfig, model: str, messages: list[dict[str, str]], max_tokens: int
) -> tuple[str, int, int]:
    if cfg.provider == "cassette":
        entry = cfg.cassette.get("entries", {}).get(
            cassette_key(model, messages)
        ) or cfg.cassette.get("default")
        if entry is None:
            raise LookupError("cassette miss")
        text = entry["content"]
        tin = entry.get("prompt_tokens", len(json.dumps(messages)) // 4 + 1)
        tout = min(entry.get("completion_tokens", len(text) // 4 + 1), max_tokens)
        return text, tin, tout
    with httpx.Client(transport=cfg.transport, timeout=60) as client:
        resp = client.post(
            cfg.base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {cfg.api_key}"},
            json={"model": model, "messages": messages, "max_tokens": max_tokens},
        )
    resp.raise_for_status()
    data = resp.json()
    return (
        data["choices"][0]["message"]["content"],
        int(data["usage"]["prompt_tokens"]),
        int(data["usage"]["completion_tokens"]),
    )


def create_proxy_app(pool: ConnectionPool[Conn], cfg: ProxyConfig) -> FastAPI:
    app = FastAPI(title="Proving Ground budget proxy", docs_url=None, redoc_url=None)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "provider": cfg.provider, "pricing_table": cfg.pricing_table}

    @app.post("/v1/chat/completions")
    async def chat(
        request: Request, authorization: str | None = Header(default=None)
    ) -> JSONResponse:
        if int(request.headers.get("content-length", "0")) > MAX_BODY:
            raise HTTPException(413, "request too large")
        raw = await request.body()
        if len(raw) > MAX_BODY:
            raise HTTPException(413, "request too large")
        return await run_in_threadpool(_handle, raw, authorization)

    def _handle(raw: bytes, authorization: str | None) -> JSONResponse:
        token = (authorization or "").removeprefix("Bearer ").strip()
        with pool.connection() as conn:
            cred = budget.authenticate(conn, token) if token else None
        if cred is None:
            raise HTTPException(401, "invalid, expired or revoked trial credential")
        try:
            body = json.loads(raw)
            model, messages = body["model"], body["messages"]
            max_tokens = body.get("max_tokens", cfg.max_request_tokens)
            ok = (
                isinstance(model, str)
                and isinstance(messages, list)
                and messages
                and all(
                    isinstance(m, dict)
                    and isinstance(m.get("role"), str)
                    and isinstance(m.get("content"), str)
                    for m in messages
                )
                and type(max_tokens) is int
                and 1 <= max_tokens
            )
        except (ValueError, KeyError, TypeError, AttributeError):
            ok = False
        if not ok:
            raise HTTPException(
                400, "body needs model, messages[{role,content}] and integer max_tokens"
            )
        if model not in cfg.models:
            raise HTTPException(400, f"model not allowed; allowed: {list(cfg.models)}")
        max_tokens = min(max_tokens, cfg.max_request_tokens)
        messages = [{"role": m["role"], "content": m["content"]} for m in messages]
        est_in = len(
            json.dumps(messages).encode()
        )  # bytes upper-bound tokens: reservation is never under-sized
        request_hash = cassette_key(model, messages)
        with pool.connection() as conn:
            reservation = budget.reserve(
                conn,
                cred,
                _cost(cfg, est_in, max_tokens),
                est_in + max_tokens,
                model,
                request_hash,
                cfg.global_cap_micro,
            )
        if isinstance(reservation, budget.Denied):
            return JSONResponse(
                {"error": {"type": "budget_exceeded", "reason": reservation.reason}},
                status_code=402,
            )
        try:
            text, tin, tout = _upstream(cfg, model, messages, max_tokens)
        except LookupError as exc:
            with pool.connection() as conn:
                budget.release(conn, reservation, str(exc))
            return JSONResponse({"error": {"type": "cassette_miss"}}, status_code=404)
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            with pool.connection() as conn:
                budget.release(conn, reservation, f"upstream {type(exc).__name__}")
            return JSONResponse({"error": {"type": "upstream_error"}}, status_code=502)
        with pool.connection() as conn:
            budget.settle(conn, reservation, _cost(cfg, tin, tout), tin, tout)
        return JSONResponse(
            {
                "id": reservation.call_id,
                "object": "chat.completion",
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": text},
                    }
                ],
                "usage": {
                    "prompt_tokens": tin,
                    "completion_tokens": tout,
                    "total_tokens": tin + tout,
                },
            }
        )

    return app


def app_from_env() -> FastAPI:
    from proving_ground.db import make_pool

    return create_proxy_app(make_pool(max_size=20), load_config_from_env())
