"""Trusted in-container runner for image-bound tasks (stdlib only, shipped via ``python -c``).

Contract with the pinned task image: the repository is checked out at ``repo_root`` (default
``/repo``) at the plan's base commit (the host verifies the ``pg.base_commit`` image label) and the
image has ``python3``. The runner reads ONE JSON request on stdin and prints ONE marker line:

    PG_AGENT_MARKER-prefixed JSON result.

mode "export": list the repository's text files (bounded) so the host can build the agent bundle.
mode "score":  apply the submission, restore+apply the hidden tests, run setup steps and the scoring
               command, then return the case report the command wrote to $PG_CASES.

Honest limit: the command under test runs in this same container, so hostile repository code could
forge the result line. The threat model is cooperative or merely buggy agents.
"""

import collections
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

MARKER = os.environ["PG_AGENT_MARKER"]
MAX_FILES, MAX_FILE = 2000, 256_000
# Bound what is actually emitted: JSON-encoded UTF-8 bytes (escapes expand), below the host line cap.
MAX_ENCODED = 10_000_000
MAX_CASES, LOG_TAIL = 20_000, 6_000
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".tox", ".venv", "venv"}


class Reject(Exception):
    """Invalid submission content (the agent's fault)."""


class Broken(Exception):
    """Trusted material is unusable (the platform's or the task author's fault)."""


def emit(payload):
    line = MARKER + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    sys.stdout.buffer.write(line.encode("utf-8"))  # never depend on the locale's encoding
    sys.stdout.buffer.flush()


def safe_path(root, rel):
    if (
        not isinstance(rel, str)
        or not rel
        or rel.startswith("/")
        or "\\" in rel
        or ":" in rel
        or any(p in ("", ".", "..") for p in rel.split("/"))
        or rel.split("/")[0] == ".git"
    ):
        raise Reject("unsafe path %r" % (rel,))
    full = os.path.join(root, rel)
    parent = os.path.realpath(os.path.dirname(full))
    if parent != root and not parent.startswith(root + os.sep):
        raise Reject("path escapes the repository: %r" % (rel,))
    if os.path.islink(full):
        raise Reject("refusing to write through a symlink: %r" % (rel,))
    return full


def read_text(full):
    with open(full, encoding="utf-8", newline="") as handle:
        return handle.read()


def write_text(full, content):
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8", newline="") as handle:
        handle.write(content)


def export(root):
    files, total, skipped = {}, 0, 0
    for dirpath, dirnames, names in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(names):
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            try:
                if os.path.islink(full) or os.path.getsize(full) > MAX_FILE:
                    skipped += 1
                    continue
                text = read_text(full)
            except (OSError, UnicodeDecodeError):
                skipped += 1  # binary or unreadable
                continue
            cost = len(json.dumps([rel, text], ensure_ascii=False).encode("utf-8")) + 2
            if len(files) >= MAX_FILES or total + cost > MAX_ENCODED:
                skipped += 1
                continue
            files[rel] = text
            total += cost
    return {"files": files, "skipped": skipped, "bytes": total}


HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _name(line):
    name = line[4:].split("\t")[0].strip()
    if name == "/dev/null":
        return None
    if name[:2] in ("a/", "b/"):
        name = name[2:]
    return name


def parse_patch(text):
    """Strict unified-diff parser: text files only, no renames/binary/mode-only changes."""
    lines = text.split("\n")
    i, out = 0, []
    while i < len(lines):
        line = lines[i]
        if line.startswith(("rename ", "copy ", "GIT binary patch", "Binary files")):
            raise Broken("unsupported patch feature: " + line[:40])
        if not line.startswith("--- "):
            i += 1
            continue
        old = _name(line)
        i += 1
        if i >= len(lines) or not lines[i].startswith("+++ "):
            raise Broken("malformed patch header")
        new = _name(lines[i])
        i += 1
        hunks = []
        while i < len(lines) and lines[i].startswith("@@"):
            m = HUNK.match(lines[i])
            if not m:
                raise Broken("malformed hunk header")
            ostart, olen = int(m.group(1)), int(m.group(2) or 1)
            nlen = int(m.group(4) or 1)
            i += 1
            body, o, n = [], 0, 0
            while i < len(lines) and (o < olen or n < nlen or lines[i].startswith("\\")):
                cur = lines[i]
                if cur.startswith("\\"):
                    body.append(("\\", ""))
                elif cur[:1] == " ":
                    body.append((" ", cur[1:]))
                    o, n = o + 1, n + 1
                elif cur[:1] == "-":
                    body.append(("-", cur[1:]))
                    o += 1
                elif cur[:1] == "+":
                    body.append(("+", cur[1:]))
                    n += 1
                elif cur == "" and i == len(lines) - 1:
                    break
                else:
                    raise Broken("malformed hunk body")
                i += 1
            if o != olen or n != nlen:
                raise Broken("hunk length mismatch")
            hunks.append((ostart, body))
        if not hunks:
            raise Broken("patch for %r has no hunks" % (new or old,))
        out.append((old, new, hunks))
    if not out:
        raise Broken("patch contains no file changes")
    return out


def apply_hunks(original, hunks, label):
    lines = original.split("\n") if original else []
    trailing_nl = original.endswith("\n")
    if trailing_nl:
        lines.pop()
    result, pos = [], 0
    no_eol_new = False
    for ostart, body in hunks:
        start = max(ostart - 1, 0) if any(k != "+" for k, _ in body) else ostart
        if start < pos or start > len(lines):
            raise Broken("%s: hunk out of order or range" % label)
        result.extend(lines[pos:start])
        pos = start
        for idx, (kind, text) in enumerate(body):
            if kind == "\\":
                if idx > 0 and body[idx - 1][0] in ("+", " "):
                    no_eol_new = True
                continue
            if kind in (" ", "-"):
                if pos >= len(lines) or lines[pos] != text:
                    raise Broken("%s: context mismatch near line %d" % (label, pos + 1))
                if kind == " ":
                    result.append(text)
                pos += 1
            else:
                result.append(text)
    reached_end = pos == len(lines)
    result.extend(lines[pos:])
    # A file that had no final newline keeps none unless a hunk reached its last line.
    keep_no_eol = bool(original) and not trailing_nl and not reached_end
    eol = "" if no_eol_new or keep_no_eol else "\n"
    return "\n".join(result) + (eol if result else "")


def apply_patch(root, text, exc):
    """Apply a unified diff under ``root``. ``exc`` is Reject (agent input) or Broken (trusted)."""
    touched = []
    try:
        plan = parse_patch(text)
    except Broken as err:
        raise exc(str(err))
    for old, new, hunks in plan:
        target = new or old
        try:
            full = safe_path(root, target)
        except Reject as err:
            raise exc(str(err))
        try:
            if old is None:
                if os.path.exists(full):
                    raise Broken("%s already exists" % target)
                write_text(full, apply_hunks("", hunks, target))
            elif new is None:
                if apply_hunks(read_text(full), hunks, target) not in ("", "\n"):
                    raise Broken("%s: deletion does not empty the file" % target)
                os.remove(full)
            else:
                write_text(full, apply_hunks(read_text(full), hunks, target))
        except (Broken, OSError, UnicodeDecodeError) as err:
            raise exc("%s: %s" % (target, err))
        touched.append(target)
    return touched


def patch_targets(text):
    try:
        return [new or old for old, new, _ in parse_patch(text)]
    except Broken as err:
        raise Broken("test patch: %s" % err)


def run_shell(command, cwd, timeout, env):
    """Run ``sh -c``; keep only a fixed-size output tail while it runs and kill the whole process
    group on timeout. Returns (exit code or None on timeout, tail bytes)."""
    proc = subprocess.Popen(
        ["sh", "-c", command],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    tail, size = collections.deque(), [0]

    def drain():
        while True:
            chunk = proc.stdout.read1(65536)
            if not chunk:
                return
            tail.append(chunk)
            size[0] += len(chunk)
            while size[0] > 2 * LOG_TAIL and len(tail) > 1:
                size[0] -= len(tail.popleft())

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout=max(timeout, 1))
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.wait()
    reader.join(5)
    data = b"".join(tail)[-LOG_TAIL:]
    return (None if timed_out else proc.returncode), data


def score(req):
    # The image root is read-only: work on a copy inside the size-capped tmpfs workspace.
    root = os.path.join(req["workspace"], "repo")
    try:
        shutil.copytree(os.path.realpath(req["repo_root"]), root, symlinks=True)
    except (OSError, shutil.Error) as err:
        raise Broken("repository does not fit the scoring workspace: %s" % err)
    root = os.path.realpath(root)
    deadline = time.monotonic() + req["timeout_s"]
    reps = req.get("replacements") or []
    submission_patch = req.get("submission_patch")
    test_patch = req.get("test_patch")
    test_files = req.get("test_files") or {}
    hidden = list(test_files)
    if test_patch:
        hidden += patch_targets(test_patch)
    snapshot = {}
    for rel in hidden:
        full = safe_path(root, rel) if rel else None
        snapshot[rel] = read_text(full) if full and os.path.isfile(full) else None
    for rel in req.get("creations") or []:  # diff adds: nothing may exist there yet
        full = safe_path(root, rel)
        if os.path.lexists(full):
            raise Reject("add targets an existing path: %r" % (rel,))
        parts = rel.split("/")
        for n in range(1, len(parts)):
            anc = os.path.join(root, *parts[:n])
            if os.path.lexists(anc) and (os.path.islink(anc) or not os.path.isdir(anc)):
                raise Reject("add path has a non-directory parent: %r" % (rel,))
    for rel in req.get("deletions") or []:  # diff deletes: only regular files, never symlinks
        full = safe_path(root, rel)
        if not os.path.isfile(full) or os.path.islink(full):
            raise Reject("delete targets a missing or non-regular file: %r" % (rel,))
        os.remove(full)
    for rel, content in reps:
        write_text(safe_path(root, rel), content)  # Reject propagates: agent fault
    if submission_patch:
        apply_patch(root, submission_patch, Broken)  # only trusted gold patches take this path
    for rel, original in snapshot.items():  # the agent cannot influence the hidden tests
        full = safe_path(root, rel)
        if original is None:
            if os.path.isfile(full):
                os.remove(full)
        else:
            write_text(full, original)
    for rel, content in test_files.items():
        write_text(safe_path(root, rel), content)
    if test_patch:
        apply_patch(root, test_patch, Broken)
    env = dict(
        os.environ, PG_CASES="/tmp/pg_cases.json", PG_REPO=root, HOME="/tmp", PYTHONDONTWRITEBYTECODE="1"
    )
    for key in list(env):
        if key.startswith("PG_AGENT") or key.startswith("PG_PROXY"):
            del env[key]
    if os.path.exists(env["PG_CASES"]):
        os.remove(env["PG_CASES"])
    for step in req["setup_steps"]:
        code, out = run_shell(step, root, deadline - time.monotonic(), env)
        if code != 0:
            raise Broken("setup step failed (exit=%s): %s" % (code, out.decode("utf-8", "replace")))
    code, out = run_shell(req["command"], root, deadline - time.monotonic(), env)
    log = out.decode("utf-8", "replace")
    if code is None:
        return {"timeout": True, "log": log}
    cases = None
    try:
        if os.path.getsize(env["PG_CASES"]) <= 4_000_000:
            with open(env["PG_CASES"], encoding="utf-8") as handle:
                cases = json.load(handle)
    except (OSError, ValueError):
        cases = None
    if isinstance(cases, list) and len(cases) > MAX_CASES:
        cases = None
    return {"exit": code, "cases": cases, "log": log}


def main():
    try:
        req = json.loads(sys.stdin.read())
        if req["mode"] == "export":
            emit(export(os.path.realpath(req["repo_root"])))
        else:
            emit(score(req))
    except Reject as err:
        emit({"invalid_submission": str(err)[:500]})
    except Broken as err:
        emit({"error": str(err)[:1500]})
    except Exception as err:  # noqa: BLE001 - report, never crash silently
        emit({"error": "runner failure: %s: %s" % (type(err).__name__, str(err)[:500])})


main()
