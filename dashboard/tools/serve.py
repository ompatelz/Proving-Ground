# ruff: noqa: E501, E402
"""Local dashboard server: static files plus a read-only proxy to the API.

The browser never sees the API token. Only GET /v1/... is forwarded, with the read token from
PG_READ_TOKEN, to the one --api origin; redirects are not followed.
Usage: PG_READ_TOKEN=... python dashboard/tools/serve.py --api http://127.0.0.1:8000 --port 8770
"""

import argparse
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATH_OK = re.compile(r"^/v1/[A-Za-z0-9_./?&=%:-]*$")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


def make_handler(api: str, token: str):
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(ROOT), **k)

        def end_headers(self):
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            super().end_headers()

        def do_GET(self):
            if not self.path.startswith("/v1/"):
                return super().do_GET()
            if not PATH_OK.match(self.path) or ".." in self.path:
                return self.send_error(400, "bad path")
            req = urllib.request.Request(api + self.path, headers={"Accept": "application/json"})
            if token:
                req.add_header("Authorization", f"Bearer {token}")
            try:
                with OPENER.open(req, timeout=30) as res:
                    body, status = res.read(10_000_000), res.status
            except urllib.error.HTTPError as exc:
                body, status = exc.read(100_000), exc.code
            except (urllib.error.URLError, TimeoutError):
                return self.send_error(502, "API unreachable")
            self.send_response(status if status < 300 or status >= 400 else 502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):  # the dashboard is read-only
            self.send_error(405)

        do_PUT = do_PATCH = do_DELETE = do_POST

    return Handler


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--api", required=True)
    p.add_argument("--port", type=int, default=8770)
    args = p.parse_args()
    u = urllib.parse.urlparse(args.api)
    if u.scheme not in {"http", "https"} or "@" in u.netloc or u.query or u.fragment:
        raise SystemExit("--api must be a plain http(s) origin")
    srv = ThreadingHTTPServer(
        ("127.0.0.1", args.port),
        make_handler(args.api.rstrip("/"), os.environ.get("PG_READ_TOKEN", "")),
    )
    print(f"dashboard on http://127.0.0.1:{args.port}/")
    srv.serve_forever()


if __name__ == "__main__":
    main()
