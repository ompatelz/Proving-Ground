# ruff: noqa: E501
"""Local dashboard server: a few static files plus a narrow read-only proxy to the API.

Protections: only the exact Host this server listens on is served (blocks DNS rebinding from
attacker domains that resolve to 127.0.0.1); a cross-site Origin is refused; the proxy forwards
only an allow-list of GET read routes with bounded, validated paths; redirects are never followed
and the token never leaves for another host; the token is masked if an upstream echoes it.
Usage: PG_READ_TOKEN=... python dashboard/tools/serve.py --api http://127.0.0.1:8000 --port 8770
"""

import argparse
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ID = r"[A-Za-z0-9_-]{1,128}"
ROUTES = [
    re.compile(p)
    for p in (
        r"^/v1/runs$",
        rf"^/v1/runs/{ID}$",
        rf"^/v1/runs/{ID}/trials$",
        rf"^/v1/trials/{ID}$",
        r"^/v1/comparisons$",
        rf"^/v1/comparisons/{ID}$",
    )
]
QUERY_OK = re.compile(r"^(limit|offset)=\d{1,5}(&(limit|offset)=\d{1,5})?$")
STATIC = {
    "/": "index.html",
    "/index.html": "index.html",
    "/app.js": "app.js",
    "/lib.js": "lib.js",
    "/style.css": "style.css",
    "/config.json": "config.json",
}
FIXTURE = re.compile(r"^/fixtures/v1/[A-Za-z0-9_./-]+\.json$")
TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
}
MAX_BODY = 10_000_000
CSP = "default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


def check_api_url(url: str) -> str:
    """A plain origin: https, or http only for explicit loopback. No credentials, path, query or control characters."""
    if re.search(r"[\x00-\x20\x7f\\]", url):
        raise ValueError("API URL contains control characters, spaces or backslashes")
    u = urllib.parse.urlparse(url)
    try:
        host, _ = u.hostname, u.port
    except ValueError:
        raise ValueError("API URL has an invalid port") from None
    if not host or not re.fullmatch(r"(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+)(:\d{1,5})?", u.netloc):
        raise ValueError("API URL must be a bare host[:port] with no credentials")
    if u.path not in ("", "/") or u.query or u.fragment or u.params:
        raise ValueError("API URL must be a plain origin (no path, query or fragment)")
    if u.scheme != "https" and not (
        u.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"}
    ):
        raise ValueError("API URL must use https; http is only allowed for localhost")
    return f"{u.scheme}://{u.netloc}"


def route_ok(raw: str) -> bool:
    path, _, query = raw.partition("?")
    if len(raw) > 300 or re.search(
        r"[^A-Za-z0-9_\-./?&=]", raw
    ):  # no %, backslash, controls, spaces
        return False
    if "//" in path or ".." in path or not any(r.match(path) for r in ROUTES):
        return False
    return not query or (path.count("/") <= 2 and bool(QUERY_OK.match(query)))


def make_handler(api: str, token: str, allowed_hosts: set[str], max_body: int = MAX_BODY):
    class Handler(BaseHTTPRequestHandler):
        server_version = "pg-dashboard"
        sys_version = ""

        def log_message(self, fmt, *args):  # request line only; never headers or the token
            pass

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            for k, v in (
                ("Content-Type", ctype),
                ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"),
                ("X-Content-Type-Options", "nosniff"),
                ("Referrer-Policy", "no-referrer"),
                ("Content-Security-Policy", CSP),
                ("Cross-Origin-Resource-Policy", "same-origin"),
            ):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _deny(self, status: int, why: str) -> None:
            self._send(status, why.encode(), "text/plain; charset=utf-8")

        def _guard(self) -> bool:
            host = (self.headers.get("Host") or "").lower()
            if host not in allowed_hosts:
                self._deny(421, "unexpected Host")
                return False
            origin = self.headers.get("Origin")
            if origin is not None and origin.lower() not in {f"http://{h}" for h in allowed_hosts}:
                self._deny(403, "cross-site request")
                return False
            if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
                self._deny(403, "cross-site request")
                return False
            return True

        def do_GET(self):
            if not self._guard():
                return
            path = self.path.split("?", 1)[0]
            if path in STATIC:
                return self._static(STATIC[path])
            if FIXTURE.match(self.path) and ".." not in self.path:
                return self._static(self.path.lstrip("/"))
            if not self.path.startswith("/v1/"):
                return self._deny(404, "not found")
            if not route_ok(self.path):
                return self._deny(404, "route not available")
            req = urllib.request.Request(api + self.path, headers={"Accept": "application/json"})
            if token:
                req.add_header("Authorization", f"Bearer {token}")
            try:
                with OPENER.open(req, timeout=30) as res:
                    body, status = res.read(max_body + 1), res.status
            except urllib.error.HTTPError as exc:
                body, status = exc.read(100_000), exc.code
            except (urllib.error.URLError, TimeoutError, OSError):
                return self._deny(502, "API unreachable")
            if len(body) > max_body or 300 <= status < 400:
                return self._deny(502, "API response refused")
            if token:
                body = body.replace(token.encode(), b"[masked]")
            self._send(status, body, "application/json")

        def _static(self, rel: str) -> None:
            file = (ROOT / rel).resolve()
            if ROOT not in file.parents or not file.is_file():
                return self._deny(404, "not found")
            self._send(200, file.read_bytes(), TYPES.get(file.suffix, "application/octet-stream"))

        def _no(self):  # the dashboard is read-only
            if self._guard():
                self._deny(405, "read-only")

        do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _no

    return Handler


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--api", required=True)
    p.add_argument("--port", type=int, default=8770)
    args = p.parse_args()
    try:
        api = check_api_url(args.api)
    except ValueError as exc:
        raise SystemExit(f"error: {exc}") from None
    hosts = {f"127.0.0.1:{args.port}", f"localhost:{args.port}"}
    srv = ThreadingHTTPServer(
        ("127.0.0.1", args.port), make_handler(api, os.environ.get("PG_READ_TOKEN", ""), hosts)
    )
    print(f"dashboard on http://127.0.0.1:{args.port}/")
    srv.serve_forever()


if __name__ == "__main__":
    main()
