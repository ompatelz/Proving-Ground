# ruff: noqa
"""Unit tests for the management client. HTTP is a MockTransport here; the live flow against a
real API and Postgres is tests/live/test_client_cli_live.py."""

import io
import json
from pathlib import Path

import httpx
import pytest

from proving_ground import client_cli as cc

TOKEN = "tok-secret-1234"
ENV = {"PG_CLIENT_TOKEN": TOKEN}


def go(argv, handler=None, env=ENV, stdin=None):
    seen = []

    def wrap(req):
        seen.append(req)
        return handler(req)

    transport = httpx.MockTransport(wrap) if handler else None
    code = cc.run(["--api", "http://127.0.0.1:9", *argv], env, stdin or io.StringIO(), transport)
    return code, seen


def ok(payload, status=200):
    return lambda req: httpx.Response(status, json=payload)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "ftp://127.0.0.1",
        "http://u:p@127.0.0.1",
        "http://127.0.0.1/x",
        "http://127.0.0.1?a=1",
        "http://",
    ],
)
def test_bad_urls_rejected(url):
    with pytest.raises(cc.CliError):
        cc.check_base_url(url)


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:8000", "http://localhost", "http://[::1]:1", "https://pg.example.com"]
)
def test_good_urls(url):
    assert cc.check_base_url(url).startswith("http")


def test_token_sources_and_validation():
    assert cc.read_token({"PG_CLIENT_TOKEN": TOKEN}, False, io.StringIO()) == TOKEN
    assert cc.read_token({}, True, io.StringIO(TOKEN + "\n")) == TOKEN
    for bad in ["", "short", "has space in it", "bad\x00token12"]:
        with pytest.raises(cc.CliError):
            cc.read_token({"PG_CLIENT_TOKEN": bad}, False, io.StringIO())


def test_reads_send_bearer_and_never_print_token(capsys):
    def handler(req):
        assert req.headers["authorization"] == f"Bearer {TOKEN}"
        assert req.url.params["limit"] == "5"
        return httpx.Response(200, json={"runs": []})

    code, seen = go(["runs", "list", "--limit", "5"], handler)
    assert code == 0 and len(seen) == 1
    cap = capsys.readouterr()
    assert TOKEN not in cap.out + cap.err


def test_server_echoing_token_is_redacted(capsys):
    code, _ = go(
        ["runs", "status", "r1"],
        lambda r: httpx.Response(401, json={"detail": f"bad {TOKEN}\x1b[31m"}),
    )
    err = capsys.readouterr().err
    assert code == cc.EXIT_REJECTED and TOKEN not in err and "\x1b" not in err


def test_mutating_is_dry_run_by_default(tmp_path, capsys):
    f = tmp_path / "a.json"
    f.write_text('{"name": "x"}')
    code, seen = go(["agents", "register", str(f)], ok({}))
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and seen == [] and out["dry_run"] is True and len(out["body_sha256"]) == 64


def test_dry_run_needs_no_token(tmp_path):
    f = tmp_path / "a.json"
    f.write_text("{}")
    code, seen = go(["runs", "create", str(f)], ok({}), env={})
    assert code == 0 and seen == []


def test_apply_posts_body(tmp_path):
    f = tmp_path / "a.json"
    f.write_text('{"suite_id": "s"}')
    code, seen = go(["suites", "import", str(f), "--apply"], ok({"created": True}, 201))
    assert (
        code == 0 and seen[0].method == "POST" and json.loads(seen[0].content) == {"suite_id": "s"}
    )
    assert seen[0].url.path == "/v1/suites/import"


def test_cancel_is_mutating():
    code, seen = go(["runs", "cancel", "r1"], ok({}))
    assert code == 0 and seen == []
    code, seen = go(["runs", "cancel", "r1", "--apply"], ok({}))
    assert seen[0].url.path == "/v1/runs/r1/cancel"


def test_redirect_refused_and_not_followed():
    def handler(req):
        return httpx.Response(302, headers={"location": "http://127.0.0.1:1/steal"})

    code, seen = go(["runs", "list"], handler)
    assert code == cc.EXIT_TRANSPORT and len(seen) == 1


def test_oversize_response():
    code, _ = go(
        ["--max-bytes", "1024", "runs", "list"],
        lambda r: httpx.Response(200, content=b"[" + b"1," * 2000 + b"1]"),
    )
    assert code == cc.EXIT_TRANSPORT


def test_timeout_and_unreachable():
    def slow(req):
        raise httpx.ReadTimeout("x")

    def down(req):
        raise httpx.ConnectError("refused")

    assert go(["runs", "list"], slow)[0] == cc.EXIT_TRANSPORT
    assert go(["runs", "list"], down)[0] == cc.EXIT_TRANSPORT


def test_non_json_success_is_an_error():
    assert (
        go(["runs", "list"], lambda r: httpx.Response(200, text="<html>"))[0] == cc.EXIT_TRANSPORT
    )


def test_status_mapping():
    def status(code, body):
        return lambda r: httpx.Response(code, json=body)

    assert (
        go(["agents", "list"], status(405, {"detail": "Method Not Allowed"}))[0] == cc.EXIT_NO_ROUTE
    )
    assert go(["suites", "list"], status(404, {"detail": "Not Found"}))[0] == cc.EXIT_NO_ROUTE
    assert (
        go(["runs", "status", "r1"], status(404, {"detail": "run not found"}))[0]
        == cc.EXIT_REJECTED
    )
    assert (
        go(["runs", "status", "r1"], status(403, {"detail": "read-only token"}))[0]
        == cc.EXIT_REJECTED
    )
    assert go(["runs", "status", "r1"], status(500, {}))[0] == cc.EXIT_SERVER


@pytest.mark.parametrize(
    "verdict,exp", [("pass", 0), ("fail", 1), ("inconclusive", 2), ("weird", 2)]
)
def test_gate_exit_codes(tmp_path, verdict, exp):
    f = tmp_path / "g.json"
    f.write_text('{"comparison_id": "c", "policy_id": "p"}')
    code, seen = go(["gate", "check", str(f)], ok({"verdict": verdict}))
    assert code == exp


def test_bad_ids_and_usage(capsys):
    assert go(["runs", "status", "../etc"], ok({}))[0] == cc.EXIT_CLIENT
    assert go(["runs", "status", "a/b"], ok({}))[0] == cc.EXIT_CLIENT
    with pytest.raises(SystemExit) as e:
        cc.run(["nonsense"], ENV, io.StringIO())
    assert e.value.code == cc.EXIT_CLIENT
    assert go(["runs", "list", "--limit", "0"], ok({}))[0] == cc.EXIT_CLIENT


def test_missing_token_and_insecure_api():
    assert go(["runs", "list"], ok({}), env={})[0] == cc.EXIT_CLIENT
    assert (
        cc.run(["--api", "http://example.com", "runs", "list"], ENV, io.StringIO())
        == cc.EXIT_CLIENT
    )


def test_json_input_validation(tmp_path):
    cases = {
        "dupe.json": '{"a": 1, "a": 2}',
        "nan.json": '{"a": NaN}',
        "list.json": "[1]",
        "junk.json": "{",
    }
    for name, text in cases.items():
        p = tmp_path / name
        p.write_text(text)
        with pytest.raises(cc.CliError):
            cc.load_json_file(str(p))
    with pytest.raises(cc.CliError):
        cc.load_json_file(str(tmp_path))  # a directory
    with pytest.raises(cc.CliError):
        cc.load_json_file(str(tmp_path / "missing.json"))


def test_out_is_exclusive_and_atomic(tmp_path, capsys):
    out = tmp_path / "report.json"
    code, _ = go(["--out", str(out), "runs", "list"], ok({"runs": []}))
    assert code == 0 and json.loads(out.read_text()) == {"runs": []}
    before = out.read_bytes()
    code, _ = go(["--out", str(out), "runs", "list"], ok({"runs": [1]}))
    assert code == cc.EXIT_CLIENT and out.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["report.json"]  # no temp litter


def test_query_version_passthrough():
    code, seen = go(["suites", "inspect", "s1", "--version", "v2"], ok({}))
    assert seen[0].url.path == "/v1/suites/s1" and seen[0].url.params["version"] == "v2"


@pytest.mark.parametrize(
    "url",
    [
        "http://[::1",  # unbalanced IPv6 bracket
        "http://[::1]:abc",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:-1",
        "http://[zz::1]:80",
        "http://127.0.0.1\\@evil.com",
        "http://127.0.0.1\n.evil.com",
        "http://127.0.0.1\t",
        "http://127.0.0.1 ",
        "http://\x00",
        "http://127.0.0.1/\x7f",
        "http://exämple.com",
        "https://" + "a" * 400,
        "",
    ],
)
def test_malformed_urls_are_clean_errors(url, capsys):
    with pytest.raises(cc.CliError) as e:
        cc.check_base_url(url)
    assert e.value.code == cc.EXIT_CLIENT
    assert cc.run(["--api", url, "runs", "list"], ENV, io.StringIO()) == cc.EXIT_CLIENT
    err = capsys.readouterr().err
    assert "Traceback" not in err and json.loads(err.strip().splitlines()[-1])["error"] in (
        "bad_url",
        "insecure_url",
    )


def test_valid_port_forms_still_work():
    assert cc.check_base_url("http://127.0.0.1:8000") == "http://127.0.0.1:8000"
    assert cc.check_base_url("http://[::1]:8000") == "http://[::1]:8000"
    assert cc.check_base_url("https://pg.example.com:443/") == "https://pg.example.com:443"


DEEP = 200_000


def test_deep_nested_input_file_is_clean(tmp_path, capsys):
    f = tmp_path / "deep.json"
    f.write_text("[" * DEEP + "]" * DEEP)  # a list, so the top-level check cannot save it
    f2 = tmp_path / "deepobj.json"
    f2.write_text('{"a":' + "[" * DEEP + "]" * DEEP + "}")
    for p in (f, f2):
        code, seen = go(["runs", "create", str(p), "--apply"], ok({}))
        assert code == cc.EXIT_CLIENT and seen == []
    err = capsys.readouterr().err
    assert "Traceback" not in err and "RecursionError" not in err


def test_deep_nested_server_response_is_clean(capsys):
    deep = ("[" * DEEP + "]" * DEEP).encode()
    code, _ = go(["runs", "list"], lambda r: httpx.Response(200, content=deep))
    assert code == cc.EXIT_TRANSPORT
    code, _ = go(["runs", "list"], lambda r: httpx.Response(500, content=deep))
    assert code == cc.EXIT_SERVER
    assert "Traceback" not in capsys.readouterr().err


def test_response_with_nan_or_duplicate_keys_is_rejected(capsys):
    assert (
        go(["runs", "list"], lambda r: httpx.Response(200, content=b'{"a": NaN}'))[0]
        == cc.EXIT_TRANSPORT
    )
    assert (
        go(["runs", "list"], lambda r: httpx.Response(200, content=b'{"a":1,"a":2}'))[0]
        == cc.EXIT_TRANSPORT
    )
    capsys.readouterr()


def test_existing_or_symlinked_out_rejected_before_mutating_request(tmp_path):
    body = tmp_path / "b.json"
    body.write_text('{"name": "x"}')
    out = tmp_path / "report.json"
    out.write_bytes(b"OLD")
    code, seen = go(
        ["--out", str(out), "agents", "register", str(body), "--apply"], ok({"created": True}, 201)
    )
    assert code == cc.EXIT_CLIENT and seen == [] and out.read_bytes() == b"OLD"
    link = tmp_path / "link.json"
    try:
        link.symlink_to(tmp_path / "nowhere.json")  # dangling symlink must also be refused
    except OSError:
        pytest.skip("symlinks not permitted here")
    code, seen = go(["--out", str(link), "runs", "cancel", "r1", "--apply"], ok({}))
    assert code == cc.EXIT_CLIENT and seen == [] and not (tmp_path / "nowhere.json").exists()
    code, seen = go(["--out", str(tmp_path / "nodir" / "x.json"), "runs", "list"], ok({}))
    assert code == cc.EXIT_CLIENT and seen == []


def test_out_race_keeps_old_bytes_and_still_shows_result(tmp_path, capsys, monkeypatch):
    out = tmp_path / "race.json"

    def handler(req):
        out.write_bytes(b"RACED")  # someone creates the file after the pre-check, mid-request
        return httpx.Response(200, json={"runs": []})

    code, seen = go(["--out", str(out), "runs", "list"], handler)
    assert code == cc.EXIT_CLIENT and out.read_bytes() == b"RACED"
    assert json.loads(capsys.readouterr().out) == {"runs": []}


def test_console_entrypoint_declared_and_help_works(capsys):
    import tomllib

    root = Path(__file__).resolve().parents[1]
    scripts = tomllib.loads((root / "pyproject.toml").read_text())["project"]["scripts"]
    assert scripts["proving-ground-client"] == "proving_ground.client_cli:main"
    assert scripts["proving-ground"] == "proving_ground.cli:main"  # main entrypoint untouched
    with pytest.raises(SystemExit) as e:
        cc.run(["--help"], ENV, io.StringIO())
    assert e.value.code == 0 and "suites" in capsys.readouterr().out


def test_symlink_out_rejected_even_without_symlink_privilege(tmp_path, monkeypatch):
    out = tmp_path / "s.json"
    monkeypatch.setattr(Path, "is_symlink", lambda self: self.name == "s.json")
    code, seen = go(["--out", str(out), "runs", "cancel", "r1", "--apply"], ok({}))
    assert code == cc.EXIT_CLIENT and seen == [] and not out.exists()
