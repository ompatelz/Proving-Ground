"""The in-container runner's patch/path logic, loaded as a module (no Docker, no shell)."""

import os
import textwrap

import pytest

from proving_ground.bound_exec import RUNNER_SOURCE


@pytest.fixture(scope="module")
def runner():
    os.environ.setdefault("PG_AGENT_MARKER", "M:")
    ns: dict = {"__name__": "bound_runner_under_test"}
    exec(compile(RUNNER_SOURCE.rsplit("\nmain()", 1)[0], "bound_runner.py", "exec"), ns)  # noqa: S102
    return type("R", (), ns)


def _repo(tmp_path, files):
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="")
    return os.path.realpath(tmp_path)


MOD = textwrap.dedent(
    """\
    diff --git a/calc.py b/calc.py
    --- a/calc.py
    +++ b/calc.py
    @@ -1,3 +1,3 @@
     def add(a, b):
    -    return a - b
    +    return a + b
     # end
    """
)


def test_applies_modify_create_and_delete(runner, tmp_path):
    root = _repo(
        tmp_path, {"calc.py": "def add(a, b):\n    return a - b\n# end\n", "old.txt": "x\n"}
    )
    patch = (
        MOD
        + "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1,2 @@\n+one\n+two\n"
        + "--- a/old.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n"
    )
    assert runner.apply_patch(root, patch, runner.Broken) == ["calc.py", "new.txt", "old.txt"]
    assert (tmp_path / "calc.py").read_text() == "def add(a, b):\n    return a + b\n# end\n"
    assert (tmp_path / "new.txt").read_text() == "one\ntwo\n"
    assert not (tmp_path / "old.txt").exists()


def test_context_mismatch_and_unsupported_features_are_rejected(runner, tmp_path):
    root = _repo(tmp_path, {"calc.py": "def add(a, b):\n    return a * b\n# end\n"})
    with pytest.raises(runner.Reject):
        runner.apply_patch(root, MOD, runner.Reject)
    for bad in ("rename from a\nrename to b\n", "GIT binary patch\n", "nothing useful"):
        with pytest.raises(runner.Reject):
            runner.apply_patch(root, bad, runner.Reject)


def test_agent_paths_cannot_escape_or_touch_git(runner, tmp_path):
    root = _repo(tmp_path, {"a.py": "x\n"})
    for rel in ("../x", "/etc/passwd", ".git/config", "a/../../b", "c:/x", "", "a\\b"):
        with pytest.raises(runner.Reject):
            runner.safe_path(root, rel)
    assert runner.safe_path(root, "pkg/mod.py").endswith("mod.py")


def test_symlink_targets_are_not_written_through(runner, tmp_path):
    root = _repo(tmp_path, {"real.txt": "x\n"})
    link = tmp_path / "link.txt"
    try:
        link.symlink_to(tmp_path / "real.txt")
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(runner.Reject):
        runner.safe_path(root, "link.txt")


def test_export_is_bounded_and_text_only(runner, tmp_path):
    root = _repo(tmp_path, {"a.py": "x\n", "pkg/b.py": "y\n", ".git/HEAD": "ref\n"})
    (tmp_path / "bin.dat").write_bytes(b"\xff\xfe\x00")
    out = runner.export(root)
    assert sorted(out["files"]) == ["a.py", "pkg/b.py"] and out["skipped"] == 1


def test_export_bounds_encoded_bytes_not_characters(runner, tmp_path):
    import json

    # escapes and multi-byte characters expand when JSON-encoded; the cap applies to the output
    big = 'é\x01\n"' * 40_000
    root = _repo(tmp_path, {f"f{i:02d}.txt": big for i in range(30)})
    out = runner.export(root)
    encoded = len(json.dumps(out, ensure_ascii=False).encode("utf-8"))
    assert encoded <= runner.MAX_ENCODED + 1000 and out["skipped"] > 0 and out["files"]


def _score(runner, tmp_path, files, **req):
    import shutil

    if shutil.which("sh") is None:
        pytest.skip("needs sh")
    repo = tmp_path / "image_repo"
    root = _repo(repo, files)
    work = tmp_path / "work"
    work.mkdir()
    base = {
        "repo_root": root, "workspace": str(work), "timeout_s": 30, "setup_steps": [],
        "command": "true", "replacements": [], "test_files": {},
    }  # fmt: skip
    return runner.score({**base, **req})


def test_score_applies_deletions_and_creations_before_replacements(runner, tmp_path):
    out = _score(
        runner, tmp_path, {"gone.txt": "x\n", "keep.txt": "k\n"},
        replacements=[["new.txt", "n\n"]], deletions=["gone.txt"], creations=["new.txt"],
        command="test ! -e gone.txt && test -f keep.txt && test -f new.txt",
    )  # fmt: skip
    assert out["exit"] == 0, out


@pytest.mark.parametrize(
    ("req", "why"),
    [
        ({"creations": ["keep.txt"]}, "existing path"),
        ({"creations": ["keep.txt/inner.txt"]}, "non-directory parent"),
        ({"creations": ["../x"]}, "unsafe"),
        ({"deletions": ["missing.txt"]}, "missing or non-regular"),
        ({"deletions": ["d"]}, "missing or non-regular"),
        ({"deletions": [".git/config"]}, "unsafe"),
    ],
)
def test_score_rejects_bad_creations_and_deletions_as_the_agents_fault(runner, tmp_path, req, why):
    with pytest.raises(runner.Reject, match=why):
        _score(runner, tmp_path, {"keep.txt": "k\n", "d/inner.txt": "x\n"}, **req)
