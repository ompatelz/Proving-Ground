# ruff: noqa: E501
"""The dashboard dev server against real local HTTP servers (upstream API test doubles)."""

import http.client
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path

import pytest

_p = Path(__file__).resolve().parents[1] / "dashboard" / "tools" / "serve.py"
_s = importlib.util.spec_from_file_location("pg_serve", _p)
assert _s and _s.loader
serve = importlib.util.module_from_spec(_s)
_s.loader.exec_module(serve)

TOKEN = "read-token-SECRET-123"


class Upstream(BaseHTTPRequestHandler):
    seen: list = []
    mode = "ok"
    other_port = 0

    def log_message(self, *a):
        pass

    def do_GET(self):
        Upstream.seen.append((self.path, self.headers.get("Authorization")))
        if Upstream.mode == "redirect":
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{Upstream.other_port}/steal")
            self.end_headers()
            return
        body = json.dumps(
            {"schema_version": 1, "echo": TOKEN if Upstream.mode == "echo" else "x"}
        ).encode()
        if Upstream.mode == "big":
            body = b"x" * 5000
        self.send_response(200 if Upstream.mode != "echo" else 500)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Thief(BaseHTTPRequestHandler):
    auth: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        Thief.auth.append(self.headers.get("Authorization"))
        self.send_response(200)
        self.end_headers()


def _run(handler, port=0):
    srv = ThreadingHTTPServer(("127.0.0.1", port), handler) if port is not None else None
    threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
    return srv


@pytest.fixture
def stack():
    up, thief = _run(Upstream), _run(Thief)
    Upstream.seen.clear()
    Thief.auth.clear()
    Upstream.mode, Upstream.other_port = "ok", thief.server_port
    holder = {}

    def start(max_body=serve.MAX_BODY):
        probe = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        port = probe.server_port
        probe.server_close()
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        dash = ThreadingHTTPServer(
            ("127.0.0.1", port),
            serve.make_handler(f"http://127.0.0.1:{up.server_port}", TOKEN, hosts, max_body),
        )
        threading.Thread(target=dash.serve_forever, args=(0.05,), daemon=True).start()
        holder["dash"] = dash
        return port

    yield start
    for s in (up, thief, holder.get("dash")):
        if s:
            s.shutdown()


def get(port, path, host=None, method="GET", headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    c.putheader("Host", host if host is not None else f"127.0.0.1:{port}")
    for k, v in (headers or {}).items():
        c.putheader(k, v)
    c.endheaders()
    r = c.getresponse()
    return r.status, r.read(), dict(r.getheaders())


def test_allowed_hosts_get_data_with_server_side_token(stack):
    port = stack()
    for host in (f"127.0.0.1:{port}", f"localhost:{port}", f"LOCALHOST:{port}"):
        status, body, _ = get(port, "/v1/runs", host)
        assert status == 200 and json.loads(body)["schema_version"] == 1
    assert Upstream.seen and all(a == f"Bearer {TOKEN}" for _, a in Upstream.seen)


@pytest.mark.parametrize(
    "host",
    [
        "evil.example",
        "evil.example:{port}",
        "127.0.0.1",
        "localhost",
        "127.0.0.1:1",
        "",
        "127.0.0.1:{port}.evil.example",
    ],
)
def test_hostile_host_is_refused_and_upstream_untouched(stack, host):
    port = stack()
    status, body, _ = get(port, "/v1/runs", host.format(port=port))
    assert status == 421 and TOKEN.encode() not in body
    assert get(port, "/index.html", host.format(port=port))[0] == 421
    assert Upstream.seen == []


@pytest.mark.parametrize(
    "origin",
    [
        "http://evil.example",
        "https://127.0.0.1:{port}",
        "null",
        "http://127.0.0.1:{port}.evil.example",
    ],
)
def test_cross_site_origin_is_refused(stack, origin):
    port = stack()
    assert get(port, "/v1/runs", headers={"Origin": origin.format(port=port)})[0] == 403
    assert get(port, "/v1/runs", headers={"Sec-Fetch-Site": "cross-site"})[0] == 403
    assert Upstream.seen == []
    assert get(port, "/v1/runs", headers={"Origin": f"http://localhost:{port}"})[0] == 200


@pytest.mark.parametrize(
    "path",
    [
        "/v1/runs/%2e%2e%2fhealthz",
        "/v1/runs/..%2f..%2fx",
        "/v1/../healthz",
        "/v1/runs//x",
        "/v1/runs/x/../../y",
        "/v1/runs\\x",
        "/v1/runs/a%00b",
        "/v1/runs/a%20b",
        "/v1/runs/" + "a" * 200,
        "/v1/runs?limit=x",
        "/v1/runs?foo=1",
        "/v1/runs/x?limit=5",
        "/v1/runs?limit=1&limit=2&limit=3",
    ],
)
def test_traversal_and_malformed_paths_never_reach_the_api(stack, path):
    port = stack()
    assert get(port, path)[0] == 404
    assert Upstream.seen == []


@pytest.mark.parametrize(
    "path",
    [
        "/v1/runs/abc/results",
        "/v1/runs/abc/events",
        "/v1/runs/abc/cancel",
        "/v1/trials/abc/artifacts/patch",
        "/v1/suites/s",
        "/v1/agents/a",
        "/v1/policies",
        "/v1/gates/check",
        "/healthz",
        "/v1/",
        "/v1",
    ],
)
def test_only_read_routes_are_proxied(stack, path):
    port = stack()
    assert get(port, path)[0] == 404
    assert Upstream.seen == []


def test_read_routes_and_bounded_queries_pass(stack):
    port = stack()
    for path in (
        "/v1/runs",
        "/v1/runs?limit=50&offset=0",
        "/v1/runs/abc",
        "/v1/runs/abc/trials",
        "/v1/trials/abc",
        "/v1/comparisons",
        "/v1/comparisons/abc",
    ):
        assert get(port, path)[0] == 200, path


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
def test_writes_are_refused(stack, method):
    port = stack()
    assert get(port, "/v1/runs", method=method)[0] == 405
    assert Upstream.seen == []


def test_only_dashboard_files_are_served(stack):
    port = stack()
    assert get(port, "/index.html")[0] == 200 and get(port, "/index.html?fixtures=1")[0] == 200
    assert get(port, "/fixtures/v1/runs.json")[0] == 200
    for path in (
        "/tools/serve.py",
        "/tests/test_x.py",
        "/README.md",
        "/fixtures/v1/../../tools/serve.py",
        "/..%2ftools/serve.py",
        "/fixtures/v1/%2e%2e/x.json",
    ):
        assert get(port, path)[0] == 404, path
    status, _, headers = get(port, "/index.html")
    assert (
        "default-src 'self'" in headers["Content-Security-Policy"]
        and headers["Cache-Control"] == "no-store"
    )


def test_redirect_is_never_followed_and_token_never_forwarded(stack):
    port = stack()
    Upstream.mode = "redirect"
    status, body, headers = get(port, "/v1/runs")
    assert status == 502 and "Location" not in headers
    assert Thief.auth == []


def test_token_is_masked_if_upstream_echoes_it(stack):
    port = stack()
    Upstream.mode = "echo"
    status, body, _ = get(port, "/v1/runs")
    assert status == 500 and TOKEN.encode() not in body and b"[masked]" in body


def test_oversize_upstream_response_is_refused(stack):
    port = stack(max_body=1000)
    Upstream.mode = "big"
    assert get(port, "/v1/runs")[0] == 502


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "http://example.com:8000",
        "ftp://example.com",
        "https://user:pw@example.com",
        "https://example.com/v1",
        "https://example.com/?x=1",
        "https://example.com/#f",
        "https://example.com\\evil",
        "https://exa mple.com",
        "https://example.com\n",
        "https://",
        "https://example.com:notaport",
        "http://127.0.0.1.evil.example",
        "http://localhost@evil.example",
        "https://example.com;x",
    ],
)
def test_api_url_must_be_a_plain_origin_and_http_only_for_loopback(url):
    with pytest.raises(ValueError):
        serve.check_api_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://api.example.org",
        "https://api.example.org:8443/",
        "http://127.0.0.1:8000",
        "http://localhost:8110",
        "http://[::1]:8000",
    ],
)
def test_acceptable_api_urls(url):
    assert serve.check_api_url(url).startswith(url.split("://")[0])


def test_main_refuses_remote_http(monkeypatch):
    monkeypatch.setattr("sys.argv", ["serve.py", "--api", "http://api.example.org"])
    with pytest.raises(SystemExit) as exc:
        serve.main()
    assert "https" in str(exc.value)
