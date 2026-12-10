# ruff: noqa: E501
"""Adapter-only tests for adapters/anvil (wrapper + image build). The Docker smoke needs the local
image (`python adapters/anvil/build_image.py ...`) and skips otherwise. Mock Anvil only: these
prove the bridge, not any agent capability."""

import importlib.util
import json
import shutil
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest

from proving_ground import sandbox

ROOT = Path(__file__).resolve().parents[1]
ADIR = ROOT / "adapters" / "anvil"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ADIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ad = _load("anvil_pg_adapter")
bi = _load("build_image")
MARKER = "PG_AGENT:test:"
FIXTURE = (ADIR / "fixtures" / "bundle.json").read_text()


def bundle(**task_over):
    b = json.loads(FIXTURE)
    b["task"].update(task_over)
    return json.dumps(b)


# ---- bundle validation --------------------------------------------------------------------


def test_fixture_bundle_is_valid():
    plan = ad.validate_bundle(FIXTURE)
    assert plan["timeout_s"] == 60 and list(plan["task"]["files"]) == ["solution.py"]


@pytest.mark.parametrize("key", ["scorer", "tests", "hidden_tests", "expected_patch"])
def test_extra_task_keys_such_as_a_scorer_are_refused_not_ignored(key):
    with pytest.raises(ad.Refusal) as e:
        ad.validate_bundle(bundle(**{key: "import unittest"}))
    assert e.value.code == 5 and key in e.value.message


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "../x.py",
        "a/../../x",
        "a//b",
        "./a",
        "C:\\x",
        "a\\b.py",
        "x\x00y",
        ".anvil/state",
        "",
        "a" * 300,
    ],
)
def test_unsafe_paths_refused(path):
    with pytest.raises(ad.Refusal) as e:
        ad.validate_bundle(bundle(files={path: "x"}, writable_paths=[]))
    assert e.value.code == 5


def test_structure_errors():
    for bad in [
        bundle(writable_paths=["missing.py"]),
        bundle(files={}),
        bundle(files={"a.py": 1}),
        bundle(files={"a.py": "x" * 1_000_001}, writable_paths=[]),
        bundle(writable_paths="solution.py"),
        "not json",
        "[1]",
        "[" * 100000,
        json.dumps({"task": 1}),
    ]:
        with pytest.raises(ad.Refusal) as e:
            ad.validate_bundle(bad)
        assert e.value.code == 5


@pytest.mark.parametrize(
    "config",
    [
        {"model": "gpt-5"},
        {"model_mode": "openai"},
        {"api_key": "x"},
        {"timeout_s": 0},
        {"timeout_s": 601},
        {"timeout_s": "5"},
        {"timeout_s": True},
    ],
)
def test_unsupported_config_refused(config):
    b = json.loads(FIXTURE)
    b["config"] = config
    with pytest.raises(ad.Refusal) as e:
        ad.validate_bundle(json.dumps(b))
    assert e.value.code == 6


# ---- workspace scan -----------------------------------------------------------------------


def _ws(tmp_path, files=None):
    files = files or {"solution.py": "x = 1\n", "other.py": "y = 2\n"}
    ws = tmp_path / "ws"
    ws.mkdir()
    ad.materialise(ws, files)
    return ws, files


def test_scan_unchanged_is_empty_patch(tmp_path):
    ws, files = _ws(tmp_path)
    (ws / ".anvil").mkdir()
    (ws / ".anvil" / "state.sqlite").write_bytes(b"private")  # Anvil's own dir is never a patch
    assert ad.scan_workspace(ws, files, {"solution.py"}) == []


def test_scan_reports_writable_edit(tmp_path):
    ws, files = _ws(tmp_path)
    (ws / "solution.py").write_bytes(b"x = 2\n")
    assert ad.scan_workspace(ws, files, {"solution.py"}) == [["solution.py", "x = 2\n"]]


@pytest.mark.parametrize("mutate", ["edit_readonly", "new_file", "delete", "binary"])
def test_scan_rejects_forbidden_changes(tmp_path, mutate):
    ws, files = _ws(tmp_path)
    if mutate == "edit_readonly":
        (ws / "other.py").write_text("hacked")
    elif mutate == "new_file":
        (ws / "extra.py").write_text("x")
    elif mutate == "delete":
        (ws / "other.py").unlink()
    else:
        (ws / "solution.py").write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ad.Refusal) as e:
        ad.scan_workspace(ws, files, {"solution.py"})
    assert e.value.code == 4


def test_scan_rejects_symlink(tmp_path):
    ws, files = _ws(tmp_path)
    try:
        (ws / "link").symlink_to(tmp_path)
    except OSError:
        if sys.platform != "win32":
            raise
        pytest.skip("symlinks not permitted for this Windows account")
    with pytest.raises(ad.Refusal):
        ad.scan_workspace(ws, files, {"solution.py"})


# ---- trace normalisation -------------------------------------------------------------------


def _ev(kind, data, model="mock/scripted-v1"):
    return json.dumps({"type": kind, "data": data, "model": model, "seq": 1})


def _trace(*events):
    return "\n".join(events) + "\n"


FINISHED = _ev("run_finished", {"status": "completed", "turns": 1, "summary": {"model_calls": 1}})


def test_trace_summaries_carry_no_file_contents_or_prompts():
    secret_body = "def hidden_solution(): return 'LEAK-ME'"
    text = _trace(
        _ev("run_started", {"prompt_version": "v1", "task": "t"}),
        _ev("model_request", {"messages": [{"content": secret_body}]}),
        _ev("tool_call", {"name": "read_file", "arguments": {"path": "solution.py"}}),
        _ev("tool_result", {"name": "read_file", "ok": True, "output": secret_body}),
        FINISHED,
    )
    events, final = ad.summarise_trace(text)
    blob = json.dumps(events)
    assert "LEAK-ME" not in blob and "hidden_solution" not in blob and "solution.py" not in blob
    assert [e["kind"] for e in events] == [
        "anvil:run_started",
        "anvil:tool_call",
        "anvil:tool_result",
        "anvil:run_finished",
    ]
    assert final["status"] == "completed"


def test_trace_redacts_secret_shaped_text_and_control_chars():
    events, _ = ad.summarise_trace(
        _trace(
            _ev(
                "run_started",
                {"prompt_version": "Bearer abcdefghijklmnop sk-abcdefghijklmnop12\x1b[31m"},
            ),
            FINISHED,
        )
    )
    s = events[0]["summary"]
    assert "abcdefghijklmnop" not in s and "\x1b" not in s and "[REDACTED]" in s


@pytest.mark.parametrize(
    "text",
    [
        "not json\n",
        _trace(_ev("run_started", {})),
        '{"type": 1, "data": {}}\n',
        '{"type": "x"}\n',
        pytest.param("[" * 5000 + chr(10), id="deep"),
        pytest.param("x" * 2_100_000, id="oversize"),
    ],
)
def test_invalid_traces_refused(text):
    with pytest.raises(ad.Refusal) as e:
        ad.summarise_trace(text)
    assert e.value.code == 4


# ---- end-to-end wrapper with a fake anvil -------------------------------------------------


def _fake_anvil(monkeypatch, action, code=0, stderr="", trace=None):
    def run_anvil(workspace, trace_path, timeout_s):
        action(workspace)
        trace_path.write_text(FINISHED + "\n" if trace is None else trace, encoding="utf-8")
        return subprocess.CompletedProcess([], code, "", stderr)

    monkeypatch.setattr(ad, "run_anvil", run_anvil)
    monkeypatch.setattr(ad, "provenance", lambda: {"anvil_revision": "r", "model_mode": "mock"})


def _protocol(line):
    reps, trace = sandbox.parse_result(line, MARKER, ())  # the platform's own validator
    return reps, trace


def test_no_edit_run_is_valid_unresolved(monkeypatch):
    _fake_anvil(monkeypatch, lambda ws: None)
    reps, trace = _protocol(ad.run(FIXTURE, MARKER))
    assert reps == []
    assert trace[0]["kind"] == "provenance" and "outcome=no_edit_unresolved" in trace[-1]["summary"]


def test_real_edit_is_reported_verbatim_not_invented(monkeypatch):
    _fake_anvil(
        monkeypatch,
        lambda ws: (ws / "solution.py").write_bytes(b"def add(a, b):\n    return a + b\n"),
    )
    reps, trace = _protocol(ad.run(FIXTURE, MARKER))
    assert reps == [["solution.py", "def add(a, b):\n    return a + b\n"]]
    assert "outcome=patch" in trace[-1]["summary"]


@pytest.mark.parametrize(
    "case,code",
    [
        ("crash", 3),
        ("garbage_trace", 4),
        ("not_completed", 3),
        ("readonly_edit", 4),
        ("stray_file", 4),
    ],
)
def test_failures_are_refusals_with_no_result_line(monkeypatch, case, code):
    def noop(ws):
        return None

    action, rc, trace = noop, 0, None
    if case == "crash":
        rc = 1
    elif case == "garbage_trace":
        trace = "oops\n"
    elif case == "not_completed":
        trace = _ev("run_finished", {"status": "max_turns", "turns": 8}) + "\n"
    elif case == "readonly_edit":

        def action(ws):
            (ws / "ro.py").write_bytes(b"changed")
    else:

        def action(ws):
            (ws / "new.py").write_bytes(b"x")

    _fake_anvil(monkeypatch, action, rc, "boom sk-abcdefghijklmnop123", trace)
    raw = FIXTURE
    if case == "readonly_edit":
        raw = bundle(files={"solution.py": "a", "ro.py": "b"})
    with pytest.raises(ad.Refusal) as e:
        ad.run(raw, MARKER)
    assert e.value.code == code and "abcdefghijklmnop" not in e.value.message


def test_anvil_is_launched_with_clean_env_and_no_model_arguments(monkeypatch, tmp_path):
    captured = {}

    def fake_run(argv, **kw):
        captured.update(argv=argv, **kw)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(ad.subprocess, "run", fake_run)
    monkeypatch.setattr(ad.shutil, "which", lambda name: "/usr/local/bin/anvil")
    for k, v in {
        "PG_PROXY_TOKEN": "pgt_secretsecretsecret",
        "PG_PROXY_URL": "http://p",
        "OPENAI_API_KEY": "sk-x",
        "PG_AGENT_MARKER": MARKER,
    }.items():
        monkeypatch.setenv(k, v)
    ad.run_anvil(tmp_path / "ws", tmp_path / "t.jsonl", 5)
    assert captured["argv"][1:] == [
        "--workspace",
        str(tmp_path / "ws"),
        "--trace",
        str(tmp_path / "t.jsonl"),
    ]
    assert not any(k.startswith(("PG_", "OPENAI")) for k in captured["env"])
    assert captured["cwd"] == tmp_path and captured["timeout"] == 5


def test_missing_anvil_binary_and_timeout(monkeypatch, tmp_path):
    monkeypatch.setattr(ad.shutil, "which", lambda name: None)
    with pytest.raises(ad.Refusal) as e:
        ad.run_anvil(tmp_path, tmp_path / "t", 5)
    assert e.value.code == 2
    monkeypatch.setattr(ad.shutil, "which", lambda name: "anvil")

    def slow(*a, **k):
        raise subprocess.TimeoutExpired("anvil", 5)

    monkeypatch.setattr(ad.subprocess, "run", slow)
    with pytest.raises(ad.Refusal) as e:
        ad.run_anvil(tmp_path, tmp_path / "t", 5)
    assert e.value.code == 3


def test_main_contract(monkeypatch, capsys):
    import io

    _fake_anvil(monkeypatch, lambda ws: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(FIXTURE))
    monkeypatch.delenv("PG_AGENT_MARKER", raising=False)
    assert ad.main() == 2
    monkeypatch.setenv("PG_AGENT_MARKER", MARKER)
    monkeypatch.setattr(sys, "stdin", io.StringIO(FIXTURE))
    assert ad.main() == 0
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and out.startswith(MARKER)
    monkeypatch.setattr(sys, "stdin", io.StringIO(bundle(scorer="x")))
    assert ad.main() == 5
    cap = capsys.readouterr()
    assert cap.out == "" and "scorer" in cap.err


# ---- image build tooling ------------------------------------------------------------------


def _git_repo(tmp_path, extra=None):
    repo = tmp_path / "anvil"
    (repo / "src" / "anvil").mkdir(parents=True)
    (repo / "src" / "anvil" / "__init__.py").write_text("x = 1\n")
    (repo / "pyproject.toml").write_text("[project]\nname='a'\n")
    (repo / "README.md").write_text("r\n")
    (repo / "docs").mkdir()
    (repo / "docs" / "private.md").write_text("not copied")
    (repo / ".env").write_text("SECRET=1")
    for name, text in (extra or {}).items():
        (repo / name).write_text(text)

    def run(*a):
        subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)

    run("init", "-q")
    run("add", "-A")
    run("-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "c")
    return repo


def test_build_context_has_only_package_files_and_hash_is_stable(tmp_path):
    repo = _git_repo(tmp_path)
    names = bi.tracked_package_files(repo)
    assert names == ["README.md", "pyproject.toml", "src/anvil/__init__.py"]  # no docs, no .env
    h1 = bi.source_sha256(repo, names)
    assert h1 == bi.source_sha256(repo, names)
    (repo / "src" / "anvil" / "__init__.py").write_text("x = 2\n")
    assert bi.source_sha256(repo, names) != h1
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    bi.assemble(repo, names, ctx, {"a": 1})
    files = {p.relative_to(ctx).as_posix() for p in ctx.rglob("*") if p.is_file()}
    assert files == {
        "Dockerfile",
        ".dockerignore",
        "anvil_pg_adapter.py",
        "provenance.json",
        "anvil-src/README.md",
        "anvil-src/pyproject.toml",
        "anvil-src/src/anvil/__init__.py",
    }


def test_build_refuses_secret_like_tracked_files_and_dirty_trees(tmp_path):
    repo = _git_repo(tmp_path)
    (repo / "src" / "anvil" / "token.pem").write_text("k")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    with pytest.raises(bi.BuildError):
        bi.tracked_package_files(repo)
    clean = _git_repo(tmp_path / "second")
    (clean / "src" / "anvil" / "__init__.py").write_text("dirty")
    with pytest.raises(bi.BuildError, match="uncommitted"):
        bi.build(clean, "x:y", False, "python:3.12-slim")
    with pytest.raises(bi.BuildError):
        bi.tracked_package_files(tmp_path)  # not a git checkout


def test_build_cli_refuses_to_overwrite_manifest(tmp_path, capsys):
    m = tmp_path / "m.json"
    m.write_text("old")
    assert bi.main(["--anvil-src", str(tmp_path), "--manifest", str(m)]) == 3
    assert m.read_text() == "old"


def test_dockerignore_excludes_secrets_and_state():
    lines = (ADIR / ".dockerignore").read_text().split()
    for needed in (".git", ".env", ".anvil", "*.sqlite", "*.jsonl", ".venv"):
        assert needed in lines


# ---- real container smoke -----------------------------------------------------------------


def _image_ready():
    try:
        r = subprocess.run(
            ["docker", "image", "inspect", "pg-anvil-adapter:local"],
            capture_output=True,
            timeout=20,
        )
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


needs_image = pytest.mark.skipif(
    not _image_ready(), reason="build the image with adapters/anvil/build_image.py"
)


def _in_sandbox(command, bundle_text, name):
    return sandbox.run_agent(
        # unique per call: several sessions/CI jobs can share one Docker engine, and a fixed name
        # makes `docker run` exit 125 (name conflict) while another run holds it
        name=f"{name}-{uuid.uuid4().hex[:8]}",
        labels={"pg.test": "anvil"},
        image="pg-anvil-adapter:local",
        command=command,
        bundle=bundle_text,
        env={"PG_ATTEMPT_NO": "1", "PG_PROXY_TOKEN": "pgt_notforanvil123456"},
        marker=MARKER,
        network=None,
        limits={"memory_mb": 256, "cpus": 1, "pids": 64},
        timeout_s=90,
        stop=threading.Event(),
    )


@needs_image
def test_real_anvil_in_real_sandbox_gives_valid_unresolved_result():
    run = _in_sandbox(["anvil-pg-adapter"], FIXTURE, "pg-anvil-smoke-1")
    assert (run.outcome, run.exit_code, len(run.result_lines)) == ("exited", 0, 1)
    reps, trace = sandbox.parse_result(run.result_lines[0], MARKER, ("pgt_notforanvil123456",))
    assert reps == []
    kinds = [t["kind"] for t in trace]
    assert kinds[0] == "provenance" and "anvil:run_finished" in kinds
    prov = json.loads(trace[0]["summary"])
    assert (
        prov["model_mode"] == "mock"
        and len(prov["anvil_revision"]) == 40
        and len(prov["source_sha256"]) == 64
    )
    assert (
        "status=completed" in [t for t in trace if t["kind"] == "anvil:run_finished"][0]["summary"]
    )
    assert "outcome=no_edit_unresolved" in trace[-1]["summary"]
    assert "def add" not in json.dumps(trace)  # task file text never reaches the trace


@needs_image
def test_container_refuses_a_bundle_that_leaks_a_scorer():
    run = _in_sandbox(["anvil-pg-adapter"], bundle(scorer="import unittest"), "pg-anvil-smoke-2")
    assert run.exit_code == 5 and run.result_lines == [] and "scorer" in run.log_tail


@needs_image
def test_container_isolation_as_run_by_the_platform_sandbox():
    probe = (
        "import json,os,socket,sys\n"
        "r={'uid':os.getuid(),'env_pg':sorted(k for k in os.environ if k.startswith('PG_') and k!='PG_AGENT_MARKER')}\n"
        "try: open('/usr/local/x','w'); r['root_writable']=True\n"
        "except OSError: r['root_writable']=False\n"
        "try: socket.create_connection(('1.1.1.1',53),timeout=2); r['network']=True\n"
        "except OSError: r['network']=False\n"
        "r['anvil_present']=__import__('shutil').which('anvil') is not None\n"
        "print(os.environ['PG_AGENT_MARKER']+json.dumps({'replacements':[],'trace':[{'kind':'note','summary':json.dumps(r)}]}))\n"
    )
    run = _in_sandbox(["python", "-c", probe], FIXTURE, "pg-anvil-smoke-3")
    _, trace = sandbox.parse_result(run.result_lines[0], MARKER, ())
    r = json.loads(trace[0]["summary"])
    assert (
        r["uid"] == 65534
        and r["root_writable"] is False
        and r["network"] is False
        and r["anvil_present"]
    )
    assert r["env_pg"] == [
        "PG_ATTEMPT_NO",
        "PG_PROXY_TOKEN",
    ]  # the platform passes these; the wrapper strips them for anvil


def test_trace_with_odd_field_types_is_summarised_not_crashed():
    odd = _trace(
        _ev("model_response", {"tool_calls": 5, "turn": None}),
        _ev("tool_call", {"name": 1, "arguments": [1]}),
        _ev("tool_result", {"output": None}),
        _ev("run_finished", {"status": "completed", "summary": "nope"}),
    )
    events, final = ad.summarise_trace(odd)
    assert len(events) == 4 and final["status"] == "completed"


def test_crlf_checkout_is_normalised_so_the_shebang_survives(tmp_path, monkeypatch):
    here = tmp_path / "adapter"
    here.mkdir()
    for name in ("Dockerfile", ".dockerignore", "anvil_pg_adapter.py"):
        text = (
            (ADIR / name).read_bytes().replace(b"\n", b"\r\n")
        )  # what core.autocrlf=true produces
        (here / name).write_bytes(text)
    monkeypatch.setattr(bi, "HERE", here)
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    bi.assemble(
        _git_repo(tmp_path), ["README.md", "pyproject.toml", "src/anvil/__init__.py"], ctx, {}
    )
    for name in ("Dockerfile", ".dockerignore", "anvil_pg_adapter.py"):
        assert b"\r" not in (ctx / name).read_bytes()
    assert (ctx / "anvil_pg_adapter.py").read_bytes().startswith(b"#!/usr/bin/env python3\n")


# ---- base image provenance (no silent mismatch) ---------------------------------------------


class FakeDocker:
    """Stands in for the docker CLI: records calls, knows two base images and what gets built."""

    BASES = {
        "python:3.12-slim": ("sha256:" + "a" * 64, ["L1", "L2"]),
        "python:3.13-slim": ("sha256:" + "b" * 64, ["M1", "M2", "M3"]),
    }
    BUILT = "sha256:" + "c" * 64

    def __init__(self, built_on_top=True, retag=False):
        self.calls, self.built_on_top, self.retag = [], built_on_top, retag
        self.tags = {}

    def __call__(self, *args):
        self.calls.append(args)
        if args[:2] == ("image", "inspect"):
            fmt, ref = args[3], args[4]
            if ref in self.BUILT:
                return json.dumps(
                    self.layers_for(self.base_of_build) + ["APP"]
                    if self.built_on_top
                    else ["X", "APP"]
                )
            ids = {v[0]: v[1] for v in self.BASES.values()}
            if ref in self.tags:  # a private tag
                if self.retag:
                    return "sha256:" + "d" * 64
                ref = self.tags[ref]
            if ref in self.BASES:
                bid, layers = self.BASES[ref]
            elif ref in ids:
                bid, layers = ref, ids[ref]
            else:
                raise bi.BuildError("docker image inspect failed: no such image")
            return bid if fmt == "{{.Id}}" else json.dumps(layers)
        if args[0] == "tag":
            self.tags[args[2]] = args[1]
            return ""
        if args[0] == "build":
            iid = Path(args[args.index("--iidfile") + 1])
            ref = args[args.index("--build-arg") + 1].split("=", 1)[1]
            self.base_of_build = self.tags[ref]
            iid.write_text(self.BUILT + "\n")  # the tag we ask for is NOT what we report
            return ""
        if args[0] == "rmi":
            return ""
        raise AssertionError(args)

    def layers_for(self, bid):
        return next(v[1] for v in self.BASES.values() if v[0] == bid)


def _run_build(monkeypatch, tmp_path, base, fake=None):
    fake = fake or FakeDocker()
    monkeypatch.setattr(bi, "docker", fake)
    repo = _git_repo(tmp_path)
    return bi.build(repo, "t:1", False, base), fake


@pytest.mark.parametrize("base", ["python:3.12-slim", "python:3.13-slim"])
def test_the_requested_base_is_what_the_build_uses_and_what_is_recorded(
    monkeypatch, tmp_path, base
):
    out, fake = _run_build(monkeypatch, tmp_path, base)
    bid = FakeDocker.BASES[base][0]
    build = next(c for c in fake.calls if c[0] == "build")
    ref = build[build.index("--build-arg") + 1].split("=", 1)[1]
    assert fake.tags[ref] == bid  # BASE_IMAGE is a private tag of exactly this base's id
    assert f"pg.anvil.base_image_id={bid}" in build
    assert out["base_image"] == base and out["base_image_id"] == bid
    assert out["image_id"] == FakeDocker.BUILT  # from --iidfile, not from the mutable tag
    assert "--iidfile" in build and "--pull=false" in build


def test_different_bases_give_different_build_args(monkeypatch, tmp_path):
    a, fa = _run_build(monkeypatch, tmp_path / "a", "python:3.12-slim")
    b, fb = _run_build(monkeypatch, tmp_path / "b", "python:3.13-slim")
    ba = next(c for c in fa.calls if c[0] == "build")
    bb = next(c for c in fb.calls if c[0] == "build")
    assert ba[ba.index("--build-arg") + 1] != bb[bb.index("--build-arg") + 1]
    assert a["base_image_id"] != b["base_image_id"]


def test_mismatched_layers_or_a_moved_base_tag_fail_the_build(monkeypatch, tmp_path):
    with pytest.raises(bi.BuildError, match="requested base"):
        _run_build(monkeypatch, tmp_path / "a", "python:3.12-slim", FakeDocker(built_on_top=False))
    with pytest.raises(bi.BuildError, match="changed during"):
        _run_build(monkeypatch, tmp_path / "b", "python:3.12-slim", FakeDocker(retag=True))


@pytest.mark.parametrize("base", ["-x", "a b", "", "x;y", "a" * 300])
def test_invalid_base_references_refused_before_docker_is_touched(monkeypatch, tmp_path, base):
    fake = FakeDocker()
    monkeypatch.setattr(bi, "docker", fake)
    with pytest.raises(bi.BuildError):
        bi.build(_git_repo(tmp_path), "t:1", False, base)
    assert fake.calls == []


def test_missing_local_base_fails_instead_of_pulling(monkeypatch, tmp_path):
    with pytest.raises(bi.BuildError):
        _run_build(monkeypatch, tmp_path, "python:9.9-nope")


def test_dockerfile_takes_the_base_as_an_arg():
    text = (ADIR / "Dockerfile").read_text()
    assert "ARG BASE_IMAGE=" in text and "FROM ${BASE_IMAGE}" in text
    assert text.count("FROM ") == 1


# ---- symlink / source boundary (real symlinks; Windows skips privilege-only cases) ---------

FAKE_SECRET = b"FAKE-SECRET-DO-NOT-COPY"


def _link(link: Path, target: Path):
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        if sys.platform != "win32":  # Linux/macOS CI must exercise these, never skip them
            raise
        pytest.skip("creating symlinks is not permitted for this Windows account")


def _outside(tmp_path):
    out = tmp_path / "outside"
    out.mkdir()
    (out / "secret.txt").write_bytes(FAKE_SECRET)
    (out / "__init__.py").write_bytes(FAKE_SECRET)
    return out


def _context_holds_secret(ctx: Path) -> bool:
    return any(FAKE_SECRET in p.read_bytes() for p in ctx.rglob("*") if p.is_file())


def _commit(repo):
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "x"],
        check=True,
        capture_output=True,
    )


def test_git_tracked_symlink_to_outside_secret_is_refused(tmp_path):
    outside = _outside(tmp_path)
    repo = _git_repo(tmp_path)
    (repo / "README.md").unlink()
    _link(repo / "README.md", outside / "secret.txt")
    _commit(repo)  # git now stores README.md as a symlink (mode 120000)
    with pytest.raises(bi.BuildError, match="symlink"):
        bi.tracked_package_files(repo)
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    with pytest.raises(bi.BuildError):
        bi.assemble(repo, ["README.md", "pyproject.toml", "src/anvil/__init__.py"], ctx, {})
    assert not _context_holds_secret(ctx)


def test_symlinked_parent_directory_is_refused_and_never_read(tmp_path):
    outside = _outside(tmp_path)
    repo = _git_repo(tmp_path)  # tracked as the real src/anvil/__init__.py
    names = bi.tracked_package_files(repo)
    shutil.rmtree(repo / "src" / "anvil")
    _link(repo / "src" / "anvil", outside)  # same names now resolve outside the checkout
    with pytest.raises(bi.BuildError, match="symlink|outside"):
        bi.tracked_package_files(repo)
    with pytest.raises(bi.BuildError):
        bi.source_sha256(repo, names)
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    with pytest.raises(bi.BuildError):
        bi.assemble(repo, names, ctx, {})  # boundary is re-checked during assembly
    assert not _context_holds_secret(ctx)


def test_file_swapped_for_a_symlink_after_selection_is_caught_at_copy_time(tmp_path):
    outside = _outside(tmp_path)
    repo = _git_repo(tmp_path)
    names = bi.tracked_package_files(repo)  # passes: everything is a regular file right now
    (repo / "pyproject.toml").unlink()
    _link(repo / "pyproject.toml", outside / "secret.txt")
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    with pytest.raises(bi.BuildError):
        bi.assemble(repo, names, ctx, {})
    assert not _context_holds_secret(ctx)


def test_resolved_path_outside_root_is_refused_even_without_link_flags(tmp_path, monkeypatch):
    outside = _outside(tmp_path)
    repo = _git_repo(tmp_path)
    monkeypatch.setattr(bi, "_is_link", lambda path: False)  # simulate a link the lstat checks miss
    (repo / "README.md").unlink()
    _link(repo / "README.md", outside / "secret.txt")
    with pytest.raises(bi.BuildError, match="outside"):
        bi.read_source(repo, "README.md")


def test_plain_repo_still_reads_fine(tmp_path):
    repo = _git_repo(tmp_path)
    assert bi.read_source(repo, "README.md") == (repo / "README.md").read_bytes()


# ---- provenance: the recorded hash describes the bytes that were copied -----------------------


def test_edit_between_hash_and_copy_cannot_split_hash_from_image_bytes(tmp_path):
    repo = _git_repo(tmp_path)
    names = bi.tracked_package_files(repo)
    files = bi.snapshot(repo, names)
    digest = bi.digest_of(files)
    (repo / "src" / "anvil" / "__init__.py").write_bytes(b"x = 'edited concurrently'\n")
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    bi.assemble(repo, names, ctx, {}, files)  # copies the hashed snapshot, not the live file
    bi.verify_context(ctx, names, digest)
    assert (ctx / "anvil-src/src/anvil/__init__.py").read_bytes() != b"x = 'edited concurrently'\n"
    # the old behaviour (re-reading live files at copy time) is detected, never silently recorded
    ctx2 = tmp_path / "ctx2"
    ctx2.mkdir()
    bi.assemble(repo, names, ctx2, {})
    with pytest.raises(bi.BuildError, match="does not match"):
        bi.verify_context(ctx2, names, digest)


def _edit_after_snapshot(monkeypatch, repo, commit=False):
    real = bi.snapshot

    def snap(src, names):
        out = real(src, names)
        (repo / "src" / "anvil" / "__init__.py").write_bytes(b"x = 'changed after read'\n")
        if commit:
            _commit(repo)
        return out

    monkeypatch.setattr(bi, "snapshot", snap)


def test_checkout_changing_during_the_read_fails_the_build(monkeypatch, tmp_path):
    monkeypatch.setattr(bi, "docker", FakeDocker())
    repo = _git_repo(tmp_path / "a")
    _edit_after_snapshot(monkeypatch, repo)  # clean tree becomes dirty mid-build
    with pytest.raises(bi.BuildError, match="changed while"):
        bi.build(repo, "t:1", False, "python:3.12-slim")
    repo2 = _git_repo(tmp_path / "b")
    _edit_after_snapshot(monkeypatch, repo2, commit=True)  # HEAD moves mid-build
    with pytest.raises(bi.BuildError, match="changed while"):
        bi.build(repo2, "t:1", False, "python:3.12-slim")


def test_manifest_hash_is_of_the_copied_bytes_for_a_declared_dirty_build(monkeypatch, tmp_path):
    fake = FakeDocker()
    monkeypatch.setattr(bi, "docker", fake)
    repo = _git_repo(tmp_path)
    (repo / "src" / "anvil" / "__init__.py").write_bytes(b"x = 'dirty but declared'\n")
    seen = {}
    real_assemble = bi.assemble

    def spy(src, names, context, provenance, files=None):
        real_assemble(src, names, context, provenance, files)
        seen["copied"] = {n: (context / "anvil-src" / n).read_bytes() for n in names}
        # a late edit of the live file (still dirty, so git state looks unchanged)
        (repo / "src" / "anvil" / "__init__.py").write_bytes(b"x = 'edited after copy'\n")

    monkeypatch.setattr(bi, "assemble", spy)
    out = bi.build(repo, "t:1", True, "python:3.12-slim")
    assert out["source_dirty"] is True
    assert out["source_sha256"] == bi.digest_of(seen["copied"])
    assert seen["copied"]["src/anvil/__init__.py"] == b"x = 'dirty but declared'\n"
    live = bi.source_sha256(repo, sorted(seen["copied"]))
    assert out["source_sha256"] != live  # the live tree moved on; the manifest did not follow it


def test_a_context_that_differs_from_the_hash_is_never_built(monkeypatch, tmp_path):
    fake = FakeDocker()
    monkeypatch.setattr(bi, "docker", fake)
    real_assemble = bi.assemble

    def corrupt(src, names, context, provenance, files=None):
        real_assemble(src, names, context, provenance, files)
        (context / "anvil-src" / "README.md").write_bytes(b"tampered")

    monkeypatch.setattr(bi, "assemble", corrupt)
    with pytest.raises(bi.BuildError, match="does not match"):
        bi.build(_git_repo(tmp_path), "t:1", False, "python:3.12-slim")
    assert not any(c[0] == "build" for c in fake.calls)
