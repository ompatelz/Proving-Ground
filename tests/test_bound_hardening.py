"""Review-driven hardening of bound execution: volumes, effective limits, owned-volume cleanup,
non-ASCII export. Real Docker and PostgreSQL; nothing is pulled and no cleanup is engine-wide."""

import json
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import pytest
from conftest import requires_platform
from test_bound_exec import (
    BASE,
    BUGGY,
    FIXED,
    OLD_TEST,
    SCORER_PY,
    _agent,
    _bind,
    _gold,
    _results,
    _run,
    _suite,
    api,  # noqa: F401  (fixture)
    drain,
)

from proving_ground import bound_exec, sandbox

pytestmark = requires_platform

UNI = "s = 'naïve ✓ 日本語'\n"


def _build(tag, extra="", with_uni=False):
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "repo" / "tests").mkdir(parents=True)
        (root / "repo" / "calc.py").write_bytes(BUGGY.encode())
        (root / "repo" / "util.py").write_bytes(b"def neg(x):\n    return -x\n")
        (root / "repo" / "tests" / "__init__.py").write_bytes(b"")
        (root / "repo" / "tests" / "test_old.py").write_bytes(OLD_TEST.encode())
        if with_uni:
            (root / "repo" / "uni.py").write_bytes(UNI.encode("utf-8"))
        (root / "pg_score.py").write_bytes(SCORER_PY.encode())
        dockerfile = (
            "FROM python:3.12-slim\n"
            f"LABEL pg.base_commit={BASE}\n"
            "COPY repo /repo\nCOPY pg_score.py /opt/pg_score.py\n" + extra
        )
        (root / "Dockerfile").write_bytes(dockerfile.encode())
        subprocess.run(["docker", "build", "-q", "-t", tag, str(root)], check=True)
    out = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", tag],
        capture_output=True,
        text=True,
        check=True,
    )
    return tag.split(":")[0] + "@" + out.stdout.strip()


@pytest.fixture(scope="module")
def good_image():
    return _build("pg-bound-hard:1", with_uni=True)


@pytest.fixture(scope="module")
def volume_image():
    return _build("pg-bound-vol:1", "RUN mkdir /data && chmod 777 /data\nVOLUME /data\n")


@pytest.fixture(scope="module")
def agent_volume_image():
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "Dockerfile").write_bytes(b"FROM python:3.12-slim\nVOLUME /data\n")
        subprocess.run(["docker", "build", "-q", "-t", "pg-agent-vol:1", d], check=True)
    return "pg-agent-vol:1"


@pytest.mark.docker
def test_task_images_declaring_volumes_are_rejected(api, pool, volume_image):  # noqa: F811
    _bind(api, _suite(volume_image))
    gold = _gold(api, pool, 120)
    assert {v[0] for v in gold.values()} == {"scorer_error"}
    assert all("declares VOLUME" in v[2] for v in gold.values()), gold


@pytest.mark.docker
def test_agent_limits_are_the_tighter_of_run_and_task_and_agent_volumes_rejected(
    api,  # noqa: F811
    pool,
    good_image,
    agent_volume_image,
    monkeypatch,
):
    _bind(api, _suite(good_image, memory=128, timeout=40))  # the run's default is 256 MB
    ctl = api.post("/v1/suites/bound-e2e/controls/run", params={"version": "v1"}).json()
    drain(pool, seconds=240)
    keys = ("gold_run_id", "empty_run_id")
    ok = api.post(
        "/v1/suites/controls",
        json={"suite_id": "bound-e2e", "version": "v1", **{k: ctl[k] for k in keys}},
    ).json()
    assert ok["controls_verified"] is True
    seen = []
    real = sandbox.run_agent

    def spy(**kw):
        seen.append((kw["image"], kw["limits"], kw["timeout_s"]))
        return real(**kw)

    monkeypatch.setattr(sandbox, "run_agent", spy)
    patches = {f"b{i}": [["calc.py", FIXED]] for i in range(2)}
    good = _run(api, _agent(api, patches), "lim-run")
    drain(pool, seconds=240)
    calls = [c for c in seen if c[0] == "python:3.12-slim"]
    assert calls and all(c[1]["memory_mb"] == 128 and c[2] <= 40 for c in calls), seen
    with pool.connection() as c:
        prov = c.execute(
            "SELECT provenance FROM results JOIN trials USING (trial_id) WHERE run_id=%s LIMIT 1",
            (good.json()["run_id"],),
        ).fetchone()["provenance"]
    assert prov["agent_effective_limits"]["memory_mb"] == 128
    assert prov["scorer_effective_limits"]["workspace_mb"] == 128 // 2 - 32
    vol_agent = api.post(
        "/v1/agents",
        json={
            "name": "vol",
            "version": "1",
            "adapter": "mock",
            "image": agent_volume_image,
            "model": "m",
            "source_revision": "a" * 40,
            "config": {},
        },
    ).json()["agent_id"]
    bad = _run(api, vol_agent, "vol-run")
    drain(pool, seconds=120)
    res = _results(pool, bad.json()["run_id"])
    assert {v[0] for v in res.values()} == {"scorer_error"}
    assert all("VOLUME" in v[2] for v in res.values())


@pytest.mark.docker
def test_export_preserves_non_ascii_files(good_image):
    plan = {"limits": {"memory_mb": 256, "cpu_count": 1, "pids": 64, "timeout_s": 60}}
    runnable, why = bound_exec.resolve_image(good_image, BASE)
    assert runnable, why
    out = bound_exec.export_repo(
        runnable, name="pg-export-unicode-test", labels={}, plan=plan, stop=threading.Event()
    )
    assert not out.error, out.error
    assert out.files["uni.py"] == UNI


@pytest.mark.docker
def test_remove_container_takes_its_own_anonymous_volumes():
    name = "pg-test-volowner-" + str(time.time_ns())
    subprocess.run(
        ["docker", "run", "-d", "--name", name, "-v", "/data", "python:3.12-slim", "sleep", "60"],
        check=True,
        capture_output=True,
    )
    mounts = json.loads(
        subprocess.run(
            ["docker", "inspect", "--format", "{{json .Mounts}}", name],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    volume = next(m["Name"] for m in mounts if m["Destination"] == "/data")
    sandbox.remove_container(name)
    gone = subprocess.run(["docker", "volume", "inspect", volume], capture_output=True)
    assert gone.returncode != 0  # removed with its owner; no prune of any kind was involved
