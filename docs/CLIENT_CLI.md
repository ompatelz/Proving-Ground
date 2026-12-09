# Management client CLI (F22)

`python -m proving_ground.client_cli` is a standalone HTTP client for the `/v1` API. It talks to a
running API only: no database access, no task execution, no file reads except the JSON files you
name. It is not yet wired into the `proving-ground` entrypoint (`cli.py` is platform-owned).

Based on `ompatelz/pg-platform` a058117. Everything below is capability of the harness; all runs in
the evidence use mock agents on the synthetic suite and say nothing about real agent quality.

## Quick start (clean machine)

```sh
uv sync                                   # Python 3.12, httpx is already a dependency
# 1. a reachable API (see docs/PLATFORM.md): Postgres, `migrate`, `serve`, and a `worker`
export PG_API_URL=http://127.0.0.1:8000   # or pass --api
export PG_CLIENT_TOKEN=<read or write token>   # or: echo "$TOKEN" | ... --token-stdin
python -m proving_ground.client_cli runs list
python -m proving_ground.client_cli suites import suite.json            # dry run, sends nothing
python -m proving_ground.client_cli suites import suite.json --apply    # really imports
```

## Commands

| Command | Route | Token | Mutating |
|---|---|---|---|
| `suites import FILE` | `POST /v1/suites/import` | write | yes |
| `suites list` | `GET /v1/suites` | read | no, **route missing** |
| `suites inspect ID [--version V]` | `GET /v1/suites/{id}` | read | no |
| `agents register FILE` | `POST /v1/agents` | write | yes |
| `agents list` | `GET /v1/agents` | read | no, **route missing** |
| `agents inspect ID` | `GET /v1/agents/{id}` | read | no |
| `runs create FILE` | `POST /v1/runs` | write | yes |
| `runs list [--limit --offset]` | `GET /v1/runs` | read | no |
| `runs status ID` | `GET /v1/runs/{id}` | read | no |
| `runs cancel ID` | `POST /v1/runs/{id}/cancel` | write | yes |
| `runs trials ID [--limit --offset]` | `GET /v1/runs/{id}/trials` | read | no |
| `runs results ID` | `GET /v1/runs/{id}/results` | read | no |
| `comparisons create FILE` | `POST /v1/comparisons` | write | yes |
| `comparisons list` / `read ID` | `GET /v1/comparisons[/{id}]` | read | no |
| `policies register FILE` | `POST /v1/policies` | write | yes |
| `policies list` / `read ID` | `GET /v1/policies[/{id}]` | read | no, **routes missing** |
| `gate check FILE` | `POST /v1/gates/check` | write | no run data changes (records a gate check) |

Global options go before the command: `--api URL`, `--token-stdin`, `--timeout S` (overall
wall-clock per call, default 30), `--max-bytes N` (response cap, default 8 MiB), `--out FILE`.
Request bodies are the exact JSON objects the API documents; the CLI does not invent a schema.
Not covered: trial artifacts and the event stream (`/v1/trials/{id}`, `.../artifacts/{kind}`,
`/v1/runs/{id}/events`).

### Backend routes that do not exist yet

`GET /v1/suites`, `GET /v1/agents`, `GET /v1/policies` and `GET /v1/policies/{id}` are absent from
`api.py` as of a058117 (reported to the platform owner). Those verbs are implemented and exit **6**
with `backend_route_missing` until the routes land; the CLI expects
`{"schema_version":1,"<suites|agents|policies>":[...]}` with `limit`/`offset`, and a policy view for
the read route. F22 stays **partial** until they exist.

## Safety properties

| Property | Behaviour |
|---|---|
| Read-only by default | mutating verbs print `{"dry_run": true, ...}` (method, URL, body SHA-256) and send nothing, with no token needed, until `--apply` is given |
| Token handling | `PG_CLIENT_TOKEN` or first line of stdin with `--token-stdin`; never an argument; never printed; if a server echoes it in an error it is replaced by `[redacted]` |
| Transport | `https` anywhere, plain `http` only for `localhost`/loopback IPs; URL must have no credentials, path or query; environment proxies are ignored (`trust_env=False`) |
| Redirects | any 3xx is refused and not followed, so the bearer token cannot be forwarded |
| Bounds | input files ≤ 16 MiB regular files, JSON objects only, duplicate keys and NaN/Infinity rejected; responses capped by `--max-bytes` (checked on declared length and while streaming); overall deadline per call |
| IDs | path IDs must match `[A-Za-z0-9._:@-]{1,200}` and are percent-encoded |
| Output | JSON on stdout; errors are one JSON line on stderr with control characters stripped and length capped |
| `--out FILE` | written to a temp file in the same directory, fsynced, then hard-linked into place: it never overwrites and never leaves a partial report |

Limit: a malicious *server* can still return false data; the CLI authenticates the caller to the
server, it does not authenticate the server beyond TLS.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | success (gate `pass`, dry run, or any read) |
| 1 | gate verdict `fail` |
| 2 | gate verdict `inconclusive` (or unrecognised) |
| 3 | client error: usage, bad URL/file/ID, missing token, `--out` exists |
| 4 | transport: unreachable, timeout, redirect, oversize, non-JSON success body |
| 5 | rejected by the API (4xx: bad token, read-only token on a write, not found, conflict, invalid body) |
| 6 | the backend has no such route (404 `Not Found` / 405) |
| 7 | server error (5xx) |

## Evidence

Run on this machine against a real API process, real Postgres 17 (Docker, own database) and a real
worker (4 slots, Docker sandbox), mock agents only, no provider calls:

```sh
PG_LIVE_API=http://127.0.0.1:8131 PG_LIVE_WRITE_TOKEN=... PG_LIVE_READ_TOKEN=... \
  python -m pytest tests/live/test_client_cli_live.py tests/test_client_cli.py -v
```

* `tests/test_client_cli.py`: 31 unit cases (HTTP mocked): URL and token rules, dry-run, redirects,
  size, timeout, status-to-exit mapping, token redaction, exclusive `--out`, JSON input hardening.
* `tests/live/test_client_cli_live.py`: suite import (dry run first, then idempotent apply),
  agents, two runs to completion, trials, results export with `--out` and overwrite refusal,
  policy, comparison, gate check (exit code matches the verdict), read-token refusal (exit 5),
  wrong token, cancel, missing list routes (exit 6), non-loopback http refusal.
* The first full live pass was 8/8 at a058117; the log of the final run is
  `pgcli-run/live-evidence.txt` (local, not committed).

Not verified: https against a real certificate (only the URL rule is unit tested), large-result
behaviour beyond the cap test, Windows-only behaviour on other OSes (the hard-link `--out` needs a
filesystem with hard links), and anything about real agents or public benchmarks.
