"""Standalone HTTP management client for the Proving Ground API (requirement F22).

``python -m proving_ground.client_cli --help``. It only speaks HTTP to a running API: it never
touches the database, runs task code or reads anything except the JSON files you name.

Safety defaults: mutating verbs are a dry run unless ``--apply`` is given; the token comes from
``PG_CLIENT_TOKEN`` or ``--token-stdin`` (never argv); plain ``http`` is accepted only for loopback
hosts; redirects are refused (so the bearer token cannot follow one); responses, input files and
the wall-clock time of a call are bounded; ``--out`` writes atomically and never overwrites.
"""

import argparse
import hashlib
import ipaddress
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import quote, urlsplit

import httpx

EXIT_OK, EXIT_GATE_FAIL, EXIT_GATE_INCONCLUSIVE = 0, 1, 2
EXIT_CLIENT, EXIT_TRANSPORT, EXIT_REJECTED, EXIT_NO_ROUTE, EXIT_SERVER = 3, 4, 5, 6, 7
MAX_INPUT_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_RESPONSE = 8 * 1024 * 1024
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,199}")
_TOKEN = re.compile(r"[\x21-\x7e]{8,512}")  # printable ASCII, no whitespace: no header injection


class CliError(Exception):
    def __init__(self, code: int, kind: str, message: str) -> None:
        super().__init__(message)
        self.code, self.kind, self.message = code, kind, message


def check_base_url(url: str) -> str:
    bad = CliError(EXIT_CLIENT, "bad_url", "API URL must be http(s)://host[:port]")
    # Only printable, non-space ASCII; no backslash (parsers disagree on it, e.g. host\@evil).
    if len(url) > 300 or re.search(r"[^\x21-\x7e]|\\", url):
        raise bad
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError for a non-numeric or out-of-range port
    except ValueError as exc:  # malformed IPv6 brackets, bad netloc or port
        raise bad from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise bad
    if (
        parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or parts.path not in ("", "/")
    ):
        raise CliError(EXIT_CLIENT, "bad_url", "API URL must not carry credentials, path or query")
    if parts.scheme == "http":
        host = parts.hostname
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = host.lower() == "localhost"
        if not loopback:
            raise CliError(
                EXIT_CLIENT, "insecure_url", "plain http is only allowed for loopback; use https"
            )
    return f"{parts.scheme}://{parts.netloc}"


def read_token(env: dict[str, str], from_stdin: bool, stdin: Any) -> str:
    if from_stdin:
        raw = stdin.readline(1024)
    else:
        raw = env.get("PG_CLIENT_TOKEN", "")
    token = raw.strip()
    if not _TOKEN.fullmatch(token):
        raise CliError(
            EXIT_CLIENT,
            "no_token",
            "set PG_CLIENT_TOKEN or pass --token-stdin (8-512 printable chars)",
        )
    return str(token)


def _no_constant(name: str) -> NoReturn:
    raise ValueError(f"non-finite number {name}")


def _no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k!r}")
        out[k] = v
    return out


def load_json_file(path: str) -> dict[str, Any]:
    p = Path(path)
    try:
        if not p.is_file():
            raise CliError(EXIT_CLIENT, "bad_input", f"{path}: not a regular file")
        with p.open("rb") as f:
            raw = f.read(MAX_INPUT_BYTES + 1)
    except OSError as exc:
        raise CliError(EXIT_CLIENT, "bad_input", f"{path}: {exc.strerror}") from exc
    if len(raw) > MAX_INPUT_BYTES:
        raise CliError(EXIT_CLIENT, "bad_input", f"{path}: larger than {MAX_INPUT_BYTES} bytes")
    try:
        body = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_no_dupes, parse_constant=_no_constant
        )
    except RecursionError as exc:
        raise CliError(EXIT_CLIENT, "bad_input", f"{path}: JSON nested too deeply") from exc
    except (ValueError, UnicodeDecodeError) as exc:
        raise CliError(
            EXIT_CLIENT, "bad_input", f"{_clean(path, '')}: invalid JSON ({_clean(str(exc), '')})"
        ) from exc
    if not isinstance(body, dict):
        raise CliError(EXIT_CLIENT, "bad_input", f"{path}: top level must be a JSON object")
    return body


def write_exclusive(path: str, data: bytes) -> None:
    """Atomic and non-overwriting: write a temp file beside the target, then hard-link it into
    place (link fails if the target exists), so readers never see a partial report."""
    target = Path(path)
    if target.is_symlink() or target.exists():
        raise CliError(
            EXIT_CLIENT, "output_exists", f"{path} already exists; refusing to overwrite"
        )
    try:
        fd, tmp = tempfile.mkstemp(prefix=".pg-out-", dir=target.resolve().parent)
    except OSError as exc:
        raise CliError(EXIT_CLIENT, "bad_output", f"{path}: {exc.strerror}") from exc
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, target)
        except FileExistsError as exc:
            raise CliError(
                EXIT_CLIENT, "output_exists", f"{path} already exists; refusing to overwrite"
            ) from exc
        except OSError as exc:
            raise CliError(EXIT_CLIENT, "bad_output", f"{path}: {exc.strerror}") from exc
    finally:
        os.unlink(tmp)


def _ident(value: str, what: str) -> str:
    if not _ID.fullmatch(value):
        raise CliError(EXIT_CLIENT, "bad_id", f"invalid {what}: {value[:40]!r}")
    return quote(value, safe="")


def _clean(text: str, token: str) -> str:
    text = text.replace(token, "[redacted]") if token else text
    return re.sub(r"[^\x20-\x7e]", "?", text)[:300]


class Client:
    def __init__(
        self,
        base: str,
        token: str,
        timeout: float = 30.0,
        max_bytes: int = DEFAULT_MAX_RESPONSE,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base, self.token, self.timeout, self.max_bytes = base, token, timeout, max_bytes
        self.transport = transport

    def call(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }
        deadline = time.monotonic() + self.timeout
        buf = bytearray()
        try:
            with httpx.Client(
                base_url=self.base,
                timeout=self.timeout,
                follow_redirects=False,
                trust_env=False,  # ambient proxy variables must not see the bearer token
                transport=self.transport,
            ) as http:
                with http.stream(method, path, json=body, params=params, headers=headers) as r:
                    status = r.status_code
                    if 300 <= status < 400:
                        raise CliError(
                            EXIT_TRANSPORT,
                            "redirect_refused",
                            f"server redirected ({status}); refused",
                        )
                    declared = r.headers.get("content-length", "")
                    if declared.isdigit() and int(declared) > self.max_bytes:
                        raise CliError(
                            EXIT_TRANSPORT, "too_large", f"response exceeds {self.max_bytes} bytes"
                        )
                    for chunk in r.iter_bytes():
                        buf += chunk
                        if len(buf) > self.max_bytes:
                            raise CliError(
                                EXIT_TRANSPORT,
                                "too_large",
                                f"response exceeds {self.max_bytes} bytes",
                            )
                        if time.monotonic() > deadline:
                            raise httpx.ReadTimeout("overall deadline exceeded")
        except httpx.TimeoutException as exc:
            raise CliError(
                EXIT_TRANSPORT, "timeout", f"no complete response within {self.timeout}s"
            ) from exc
        except httpx.HTTPError as exc:
            raise CliError(
                EXIT_TRANSPORT, "unreachable", _clean(f"{type(exc).__name__}: {exc}", self.token)
            ) from exc
        try:
            data = (
                json.loads(bytes(buf), parse_constant=_no_constant, object_pairs_hook=_no_dupes)
                if buf
                else None
            )
        except (ValueError, RecursionError):  # also NaN/Infinity and duplicate keys
            data = None
        if 200 <= status < 300:
            if not isinstance(data, (dict, list)):
                raise CliError(
                    EXIT_TRANSPORT, "bad_response", "server returned a non-JSON success body"
                )
            return data
        detail = data.get("detail") if isinstance(data, dict) else None
        text = _clean(str(detail) if detail is not None else f"HTTP {status}", self.token)
        if status == 405 or (status == 404 and detail == "Not Found"):
            raise CliError(
                EXIT_NO_ROUTE, "backend_route_missing", f"this backend has no {method} {path}"
            )
        if status >= 500:
            raise CliError(EXIT_SERVER, "server_error", f"HTTP {status}: {text}")
        raise CliError(EXIT_REJECTED, "rejected", f"HTTP {status}: {text}")


# verb -> (method, path template, takes a body file, mutating)
def _plan(args: argparse.Namespace) -> tuple[str, str, bool, dict[str, Any] | None]:
    """Returns (method, path, mutating, query params) for the parsed command."""
    g, c = args.group, args.cmd
    page = {"limit": args.limit, "offset": args.offset} if hasattr(args, "limit") else None
    if g == "suites":
        if c == "import":
            return "POST", "/v1/suites/import", True, None
        if c == "list":
            return "GET", "/v1/suites", False, page
        q = {"version": args.version} if args.version else None
        return "GET", f"/v1/suites/{_ident(args.id, 'suite id')}", False, q
    if g == "agents":
        if c == "register":
            return "POST", "/v1/agents", True, None
        if c == "list":
            return "GET", "/v1/agents", False, page
        return "GET", f"/v1/agents/{_ident(args.id, 'agent id')}", False, None
    if g == "runs":
        if c == "create":
            return "POST", "/v1/runs", True, None
        if c == "list":
            return "GET", "/v1/runs", False, page
        rid = _ident(args.id, "run id")
        if c == "cancel":
            return "POST", f"/v1/runs/{rid}/cancel", True, None
        suffix = {"status": "", "trials": "/trials", "results": "/results"}[c]
        return "GET", f"/v1/runs/{rid}{suffix}", False, page if c == "trials" else None
    if g == "comparisons":
        if c == "create":
            return "POST", "/v1/comparisons", True, None
        if c == "list":
            return "GET", "/v1/comparisons", False, page
        return "GET", f"/v1/comparisons/{_ident(args.id, 'comparison id')}", False, None
    if g == "policies":
        if c == "register":
            return "POST", "/v1/policies", True, None
        if c == "list":
            return "GET", "/v1/policies", False, page
        return "GET", f"/v1/policies/{_ident(args.id, 'policy id')}", False, None
    # gate check: POST, needs the write token, records a gate_checks row but changes no run data
    return "POST", "/v1/gates/check", False, None


def _parser() -> argparse.ArgumentParser:
    class P(argparse.ArgumentParser):
        def error(self, message: str) -> NoReturn:
            self.print_usage(sys.stderr)
            print(json.dumps({"error": "usage", "message": message}), file=sys.stderr)
            raise SystemExit(EXIT_CLIENT)

    p = P(prog="proving_ground.client_cli", description=__doc__.split("\n\n")[0])
    p.add_argument("--api", default=os.environ.get("PG_API_URL", "http://127.0.0.1:8000"))
    p.add_argument("--token-stdin", action="store_true", help="read the bearer token from stdin")
    p.add_argument("--timeout", type=float, default=30.0, help="overall seconds per call")
    p.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_RESPONSE)
    p.add_argument("--out", help="also write the JSON to this new file (never overwrites)")
    groups = p.add_subparsers(dest="group", required=True, parser_class=P)

    def add(
        group: Any,
        name: str,
        *,
        file: bool = False,
        ident: str | None = None,
        mutating: bool = False,
        paged: bool = False,
        version: bool = False,
    ) -> None:
        s = group.add_parser(name)
        if file:
            s.add_argument("file", help="JSON file with the request body")
        if ident:
            s.add_argument("id", help=ident)
        if paged:
            s.add_argument("--limit", type=int, default=50)
            s.add_argument("--offset", type=int, default=0)
        if version:
            s.add_argument("--version")
        if mutating:
            s.add_argument("--apply", action="store_true", help="send it (default is a dry run)")

    suites = groups.add_parser("suites").add_subparsers(dest="cmd", required=True, parser_class=P)
    add(suites, "import", file=True, mutating=True)
    add(suites, "list", paged=True)
    add(suites, "inspect", ident="suite_id", version=True)
    agents = groups.add_parser("agents").add_subparsers(dest="cmd", required=True, parser_class=P)
    add(agents, "register", file=True, mutating=True)
    add(agents, "list", paged=True)
    add(agents, "inspect", ident="agent_id")
    runs = groups.add_parser("runs").add_subparsers(dest="cmd", required=True, parser_class=P)
    add(runs, "create", file=True, mutating=True)
    add(runs, "list", paged=True)
    add(runs, "status", ident="run_id")
    add(runs, "cancel", ident="run_id", mutating=True)
    add(runs, "trials", ident="run_id", paged=True)
    add(runs, "results", ident="run_id")
    cmps = groups.add_parser("comparisons").add_subparsers(
        dest="cmd", required=True, parser_class=P
    )
    add(cmps, "create", file=True, mutating=True)
    add(cmps, "list", paged=True)
    add(cmps, "read", ident="comparison_id")
    pols = groups.add_parser("policies").add_subparsers(dest="cmd", required=True, parser_class=P)
    add(pols, "register", file=True, mutating=True)
    add(pols, "list", paged=True)
    add(pols, "read", ident="policy_id")
    gate = groups.add_parser("gate").add_subparsers(dest="cmd", required=True, parser_class=P)
    add(gate, "check", file=True)
    return p


def _emit(obj: Any, out: str | None) -> None:
    try:
        text = json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False)
    except (RecursionError, ValueError) as exc:
        raise CliError(
            EXIT_TRANSPORT, "bad_response", "response too deeply nested to render"
        ) from exc
    print(text)  # shown first so a failed --out write never loses the result of a sent request
    if out:
        write_exclusive(out, (text + "\n").encode())


def run(
    argv: list[str], env: dict[str, str], stdin: Any, transport: httpx.BaseTransport | None = None
) -> int:
    args = _parser().parse_args(argv)
    try:
        if not 0 < args.timeout <= 600 or not 1024 <= args.max_bytes <= 64 * 1024 * 1024:
            raise CliError(EXIT_CLIENT, "usage", "--timeout must be 0-600s, --max-bytes 1KiB-64MiB")
        if getattr(args, "limit", 1) < 1 or getattr(args, "offset", 0) < 0:
            raise CliError(EXIT_CLIENT, "usage", "--limit must be >=1 and --offset >=0")
        base = check_base_url(args.api)
        if args.out:  # fail before any request: a mutation must not run and then lose its report
            try:
                out = Path(args.out)
                taken = out.is_symlink() or out.exists()
                parent_ok = out.resolve().parent.is_dir()
            except (OSError, ValueError) as exc:
                raise CliError(EXIT_CLIENT, "bad_output", "--out is not a usable path") from exc
            if taken:
                raise CliError(
                    EXIT_CLIENT, "output_exists", f"{_clean(args.out, '')} exists; not overwriting"
                )
            if not parent_ok:
                raise CliError(EXIT_CLIENT, "bad_output", "--out directory does not exist")
        method, path, mutating, params = _plan(args)
        body = load_json_file(args.file) if getattr(args, "file", None) else None
        if mutating and not args.apply:
            payload = json.dumps(body, sort_keys=True).encode() if body is not None else b""
            _emit(
                {
                    "dry_run": True,
                    "method": method,
                    "url": base + path,
                    "body_sha256": hashlib.sha256(payload).hexdigest()
                    if body is not None
                    else None,
                    "hint": "nothing was sent; add --apply to send this request",
                },
                args.out,
            )
            return EXIT_OK
        client = Client(
            base, read_token(env, args.token_stdin, stdin), args.timeout, args.max_bytes, transport
        )
        result = client.call(method, path, body, params)
        _emit(result, args.out)
        if args.group == "gate":
            verdict = str(result.get("verdict")) if isinstance(result, dict) else ""
            return {"pass": EXIT_OK, "fail": EXIT_GATE_FAIL}.get(verdict, EXIT_GATE_INCONCLUSIVE)
        return EXIT_OK
    except RecursionError:  # hostile nesting in a body being hashed/encoded
        print(
            json.dumps({"error": "bad_input", "message": "JSON nested too deeply"}), file=sys.stderr
        )
        return EXIT_CLIENT
    except CliError as exc:
        print(json.dumps({"error": exc.kind, "message": exc.message}), file=sys.stderr)
        return exc.code


def main() -> int:
    return run(sys.argv[1:], dict(os.environ), sys.stdin)


if __name__ == "__main__":
    raise SystemExit(main())
