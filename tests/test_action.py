# ruff: noqa: E501
"""Offline checks for the CI action helper. The fake service is a test double, not Proving Ground."""

import copy
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "action"
_spec = importlib.util.spec_from_file_location("pg_action", ROOT / "pg_action.py")
assert _spec and _spec.loader
pg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pg)


def load(name: str):
    return json.loads((ROOT / "fixtures" / name).read_text())


def test_identity_is_stable_and_side_specific():
    spec = load("spec.json")
    a = pg.cache_identity(spec, "base")
    assert a == pg.cache_identity(copy.deepcopy(spec), "base")
    assert a != pg.cache_identity(spec, "candidate")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s["suite"].update(hash="b" * 64),
        lambda s: s["task_hashes"].append("9" * 64),
        lambda s: s["seeds"].append(7),
        lambda s: s["budgets"].update(per_trial_usd=0.6),
        lambda s: s.update(scorer_version="scorer-1"),
        lambda s: s.update(analysis_version="analysis-1"),
        lambda s: s["image_digests"].append("sha256:" + "e" * 64),
        lambda s: s["agents"]["base"].update(git_sha="3" * 40),
        lambda s: s["agents"]["base"]["config"].update(model="other"),
        lambda s: s["agents"]["base"].update(image_digest="sha256:" + "f" * 64),
    ],
)
def test_every_input_changes_identity(mutate):
    spec = load("spec.json")
    before = pg.cache_identity(spec, "base")
    mutate(spec)
    assert pg.cache_identity(spec, "base") != before


def test_task_order_does_not_matter():
    spec = load("spec.json")
    before = pg.cache_identity(spec, "base")
    spec["task_hashes"].reverse()
    spec["seeds"].reverse()
    assert pg.cache_identity(spec, "base") == before


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s["image_digests"].__setitem__(0, "python:3.12"),
        lambda s: s["agents"]["base"].update(git_sha="main"),
        lambda s: s.update(seeds=[]),
        lambda s: s.update(seeds=[1, 1]),
        lambda s: s["budgets"].update(per_run_usd=0),
        lambda s: s["suite"].update(hash="latest"),
        lambda s: s.pop("scorer_version"),
    ],
)
def test_mutable_or_missing_inputs_are_rejected(mutate):
    spec = load("spec.json")
    mutate(spec)
    with pytest.raises(pg.ActionError):
        pg.cache_identity(spec, "base")


def test_event_boundary():
    fork = {
        "pull_request": {
            "head": {"repo": {"full_name": "x/y"}},
            "base": {"repo": {"full_name": "a/b"}},
        }
    }
    same = {
        "pull_request": {
            "head": {"repo": {"full_name": "a/b"}},
            "base": {"repo": {"full_name": "a/b"}},
        }
    }
    assert pg.check_event("evaluate", "pull_request", same, "", False) == "ok"
    assert pg.check_event("evaluate", "pull_request", fork, "", False) == "skip-fork"
    for name in ("pull_request_target", "workflow_run", "issue_comment"):
        with pytest.raises(pg.ActionError):
            pg.check_event("evaluate", name, {}, "", False)
    with pytest.raises(pg.ActionError):  # posting off by default
        pg.check_event("post", "pull_request", same, "tok", False)
    with pytest.raises(pg.ActionError):  # no explicit token
        pg.check_event("post", "pull_request", same, "", True)
    with pytest.raises(pg.ActionError):  # fork token is read-only
        pg.check_event("post", "pull_request", fork, "tok", True)
    with pytest.raises(pg.ActionError):
        pg.check_event("post", "push", {}, "tok", True)
    assert pg.check_event("post", "workflow_run", {}, "tok", True) == "ok"


def test_render_and_exit_codes():
    assert pg.exit_code("pass") == 0 and pg.exit_code("fail") == 1
    assert pg.exit_code("inconclusive") == 2 and pg.exit_code("inconclusive", "neutral") == 0
    md = pg.render(load("verdict-inconclusive.json"), "https://dash.example", synthetic_ok=True)
    assert "Inconclusive" in md and "Sample data" in md and "#/compare/cmp-fixture" in md
    assert md.startswith(pg.MARKER)


def test_synthetic_is_refused_by_default():
    with pytest.raises(pg.ActionError):
        pg.render(load("verdict-pass.json"))


def test_render_neutralises_untrusted_text():
    v = load("verdict-fail.json")
    v["synthetic"] = False
    v["reasons"] = ["<script>x</script> @octocat [click](http://evil.example) `code`"]
    v["flips"][0]["task_id"] = "@team\n<img src=x>"
    md = pg.render(v)
    md = md.split(chr(10), 1)[1]  # first line is the trusted marker
    assert (
        "<" not in md and "[click]" not in md and "@octocat" not in md and "http://evil" not in md
    )


def test_unknown_verdict_is_invalid():
    v = load("verdict-pass.json")
    v["verdict"] = "PASS"
    with pytest.raises(pg.ActionError):
        pg.validate_verdict(v)


def test_api_url_must_be_https():
    with pytest.raises(pg.ActionError):
        pg.Client("http://example.com", "t")
    with pytest.raises(pg.ActionError):  # localhost over http is test-only
        pg.Client("http://127.0.0.1:1", "t")
    pg.Client("https://example.com", "t")


class _Fake(BaseHTTPRequestHandler):
    seen: list = []
    polls = 0

    def log_message(self, *a):
        pass

    def _send(self, obj):
        data = json.dumps({"schema_version": 1, **obj}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Fake.seen.append((self.path, self.headers["Authorization"], body))
        if self.path == "/v1/runs":
            self._send({"run_id": "r-" + body["client_request_id"][:6]})
        elif self.path == "/v1/comparisons":
            self._send({"comparison_id": "cmp-1"})
        else:
            self._send(load("verdict-pass.json"))

    def do_GET(self):
        _Fake.polls += 1
        self._send({"status": "running" if _Fake.polls == 1 else "completed"})


def test_evaluate_flow_against_test_double():
    server = HTTPServer(("127.0.0.1", 0), _Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = pg.Client(
            f"http://127.0.0.1:{server.server_port}", "secret-token", allow_local=True
        )
        out = pg.evaluate(
            client, load("spec.json"), "fixture-policy", poll_s=0, sleep=lambda s: None
        )
    finally:
        server.shutdown()
    assert out["verdict"] == "pass" and out["comparison_id"] == "cmp-1"
    runs = [b for p, _, b in _Fake.seen if p == "/v1/runs"]
    assert runs[0]["reuse_completed"] is True and runs[1]["reuse_completed"] is False
    assert runs[0]["client_request_id"] != runs[1]["client_request_id"]
    assert all(auth == "Bearer secret-token" for _, auth, _ in _Fake.seen)


@pytest.mark.parametrize(
    "url",
    [
        "https://user:pw@example.com",
        "https://example.com/?next=x",
        "https://example.com/#f",
        "http://localhost:1",
        "ftp://example.com",
        "https://exa mple.com",
        "https://example.com\\evil",
        "https://",
        "https://example.com:notaport",
    ],
)
def test_unsafe_urls_are_rejected(url):
    with pytest.raises(pg.ActionError):
        pg.check_url(url, "u")
    with pytest.raises(pg.ActionError):
        pg.render(load("verdict-pass.json"), url, synthetic_ok=True)


def test_redirect_never_forwards_credentials():
    got: list = []

    class Target(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            got.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()

    class Redirect(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/steal")
            self.end_headers()

    target, hop = HTTPServer(("127.0.0.1", 0), Target), HTTPServer(("127.0.0.1", 0), Redirect)
    for srv in (target, hop):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        client = pg.Client(f"http://127.0.0.1:{hop.server_port}", "secret-token", allow_local=True)
        with pytest.raises(pg.ActionError):
            client.call("GET", "/v1/runs/x")
    finally:
        target.shutdown()
        hop.shutdown()
    assert got == []


def test_request_ids_separate_content_from_invocation():
    spec = load("spec.json")
    keys = {side: pg.cache_identity(spec, side) for side in ("base", "candidate")}
    seen: list = []

    class Client:
        def call(self, method, path, body=None):
            seen.append((path, body))
            if path == "/v1/runs":
                return {
                    "run_id": "base-1"
                    if body["reuse_completed"]
                    else "cand-" + body["client_request_id"][:8]
                }
            if path == "/v1/comparisons":
                return {"comparison_id": "c"}
            return {"status": "completed", "verdict": "pass"}

    def go(inv):
        seen.clear()
        pg.evaluate(Client(), spec, "p", poll_s=0, sleep=lambda s: None, invocation_id=inv)
        runs = [b for p, b in seen if p == "/v1/runs"]
        comp = next(b for p, b in seen if p == "/v1/comparisons")
        return runs[0]["client_request_id"], runs[1]["client_request_id"], comp["client_request_id"]

    a, b = go("inv-1"), go("inv-2")
    assert a[0] == b[0] == keys["base"]  # base reuse is content based
    assert (
        a[1] != b[1] and a[1] != keys["candidate"]
    )  # identical spec, new invocation, new candidate
    assert go("inv-1") == a  # retry of one invocation is stable
    assert a[2] != b[2]  # comparison follows the candidate run chosen


def test_comparison_identity_covers_run_ids():
    spec = load("spec.json")
    sent = []

    def run(cand_id):
        class Client:
            def call(self, method, path, body=None):
                if path == "/v1/runs":
                    return {"run_id": cand_id if not body["reuse_completed"] else "base-1"}
                if path == "/v1/comparisons":
                    sent.append(body["client_request_id"])
                    return {"comparison_id": "c"}
                return {"status": "completed", "verdict": "pass"}

        pg.evaluate(Client(), spec, "p", poll_s=0, sleep=lambda s: None, invocation_id="same")

    run("cand-A")
    run("cand-B")
    assert sent[0] != sent[1]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.update(suite=["x"]),
        lambda s: s.update(suite="x"),
        lambda s: s.update(task_hashes=[["a"]]),
        lambda s: s.update(task_hashes="abc"),
        lambda s: s.update(seeds=[[1]]),
        lambda s: s.update(seeds=[{"a": 1}]),
        lambda s: s.update(budgets=[1]),
        lambda s: s.update(budgets={"a": [1]}),
        lambda s: s.update(budgets={"a": float("nan")}),
        lambda s: s.update(budgets={"a": float("inf")}),
        lambda s: s.update(image_digests=[1]),
        lambda s: s.update(agents=[]),
        lambda s: s["agents"].update(base="x"),
        lambda s: s["agents"]["base"].update(config={"x": float("nan")}),
        lambda s: s["agents"]["base"].update(config={"x": {1, 2}}),
        lambda s: s["agents"]["base"].update(git_sha=["a"]),
        lambda s: s["agents"]["base"].update(image_digest=7),
    ],
)
def test_malformed_spec_is_a_clean_error(mutate):
    spec = load("spec.json")
    mutate(spec)
    with pytest.raises(pg.ActionError):
        pg.cache_identity(spec, "base")


@pytest.mark.parametrize("spec", [None, [], "x", 3])
def test_non_object_spec_is_a_clean_error(spec):
    with pytest.raises(pg.ActionError):
        pg.cache_identity(spec, "base")


def test_cli_render_refuses_synthetic_unless_summary_opt_in(tmp_path, capsys):
    verdict = str(ROOT / "fixtures" / "verdict-inconclusive.json")
    assert pg.main(["render", "--verdict", verdict, "--out", str(tmp_path / "no.md")]) == 3
    assert not (tmp_path / "no.md").exists()
    out = tmp_path / "yes.md"
    assert pg.main(["render", "--verdict", verdict, "--allow-synthetic", "--out", str(out)]) == 2
    md = out.read_text()
    assert "Sample data from a fixture, not an evaluation result" in md and "Inconclusive" in md
    assert (
        pg.main(["render", "--verdict", verdict, "--allow-synthetic", "--inconclusive", "neutral"])
        == 0
    )


def test_comment_post_still_refuses_synthetic_data(monkeypatch):
    # The summary-only opt-in must never reach comment posting: `post` has no allow-synthetic path.
    monkeypatch.setattr(pg, "post_comment", lambda *a, **k: pytest.fail("posted synthetic data"))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN_INPUT", "tok")
    monkeypatch.setenv("PG_POST_COMMENT", "true")
    event = ROOT / "fixtures" / "spec.json"  # any readable JSON; check_event is bypassed below
    monkeypatch.setattr(pg, "check_event", lambda *a, **k: "ok")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    argv = ["post", "--pr-number", "7", "--verdict", str(ROOT / "fixtures" / "verdict-pass.json")]
    assert pg.main(argv) == 3
