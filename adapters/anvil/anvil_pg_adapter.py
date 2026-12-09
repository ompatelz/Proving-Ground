#!/usr/bin/env python3
"""Proving Ground <-> Anvil bridge. Runs INSIDE the agent container (stdlib only).

Contract: docs/ADAPTERS.md (stdin bundle, PG_AGENT_MARKER line on stdout, exit 0 = produced a
patch, possibly empty). This wrapper materialises ONLY the bundle's task files into a private
temp workspace, runs the installed `anvil` CLI in its default deterministic MOCK mode (no model,
no network, no provider key), and turns what happened into the protocol line:

* replacements = writable files whose bytes differ from the bundle. Anvil's mock is read-only,
  so this is normally empty. An empty patch is a VALID unresolved outcome, never a fake fix.
* trace = redacted, content-free summaries of Anvil's JSONL trace plus one provenance event.
* Anything unexpected (extra bundle keys, unsupported config, anvil crash, unparsable trace,
  edits outside writable paths) is a nonzero exit with a short stderr reason and no result line.

Exit codes: 0 ok, 2 environment/usage, 3 anvil failed or timed out, 4 invalid anvil output or
workspace violation, 5 invalid bundle, 6 unsupported config.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

PROVENANCE_PATH = Path(os.environ.get("ANVIL_PG_PROVENANCE", "/opt/pg-anvil/provenance.json"))
MAX_BUNDLE = 4_000_000
MAX_FILES = 200
MAX_FILE = 1_000_000
MAX_TRACE_BYTES = 2_000_000
TASK_KEYS = {"task_id", "issue", "files", "writable_paths"}  # nothing else may cross the boundary
CONFIG_KEYS = {"command", "model_mode", "timeout_s"}
SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{12,}|pgt_[A-Za-z0-9_-]{12,}|(?i:bearer)\s+[A-Za-z0-9._~+/=-]{12,})"
)
CLEAN_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TEMP", "TMP")


class Refusal(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def redact(text: str) -> str:
    text = SECRET_RE.sub("[REDACTED]", text)
    return re.sub(r"[^\x20-\x7e]", "?", text)[:600]


def safe_rel(path: Any) -> str:
    if not isinstance(path, str) or not path or len(path) > 200 or "\x00" in path or "\\" in path:
        raise Refusal(5, "invalid file path in bundle")
    parts = path.split("/")
    if (
        path.startswith("/")
        or any(part in ("", ".", "..") for part in parts)
        or parts[0] == ".anvil"
    ):
        raise Refusal(5, "file paths must be relative, normalised and outside .anvil")
    if re.match(r"^[A-Za-z]:", path):
        raise Refusal(5, "drive-qualified paths are not allowed")
    return path


def validate_bundle(raw: str) -> dict[str, Any]:
    try:
        bundle = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise Refusal(5, "bundle is not valid JSON") from exc
    if not isinstance(bundle, dict) or not isinstance(bundle.get("task"), dict):
        raise Refusal(5, "bundle needs a task object")
    task = bundle["task"]
    extra = sorted(set(task) - TASK_KEYS)
    if extra or not TASK_KEYS <= set(task):
        # A scorer/tests field here would be a platform leak; refuse loudly instead of ignoring.
        raise Refusal(5, f"unexpected task keys {extra}" if extra else "task is missing keys")
    files, writable = task["files"], task["writable_paths"]
    if (
        not isinstance(files, dict)
        or not 0 < len(files) <= MAX_FILES
        or not isinstance(writable, list)
        or not all(isinstance(w, str) for w in writable)
        or not set(writable) <= set(files)
    ):
        raise Refusal(5, "files must be a non-empty object and writable_paths a subset of it")
    clean = {}
    for name, content in files.items():
        if not isinstance(content, str) or len(content.encode()) > MAX_FILE:
            raise Refusal(5, "file content must be a string under 1 MB")
        clean[safe_rel(name)] = content
    if len(clean) != len(files):
        raise Refusal(5, "duplicate file paths after normalisation")
    config = bundle.get("config", {})
    if not isinstance(config, dict) or set(config) - CONFIG_KEYS:
        raise Refusal(6, f"unsupported config keys {sorted(set(config) - CONFIG_KEYS)}")
    if config.get("model_mode", "mock") != "mock":
        raise Refusal(6, "only model_mode 'mock' is supported; hosted models are out of scope")
    timeout = config.get("timeout_s", 60)
    if type(timeout) is not int or not 1 <= timeout <= 600:
        raise Refusal(6, "timeout_s must be an integer 1..600")
    return {"task": {**task, "files": clean}, "timeout_s": timeout}


def materialise(root: Path, files: dict[str, str]) -> dict[str, str]:
    digests = {}
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "x", encoding="utf-8", newline="") as f:
            f.write(content)
        digests[rel] = hashlib.sha256(content.encode()).hexdigest()
    return digests


def scan_workspace(root: Path, original: dict[str, str], writable: set[str]) -> list[list[str]]:
    """Return replacements; raise Refusal(4) on any change Anvil was not allowed to make."""
    seen: set[str] = set()
    replacements = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if rel == ".anvil" or rel.startswith(".anvil/"):
            continue  # Anvil's private state directory, never part of the patch
        if path.is_symlink():
            raise Refusal(4, "workspace gained a symlink")
        if path.is_dir():
            continue
        seen.add(rel)
        if rel not in original:
            raise Refusal(4, "workspace gained a file outside the bundle")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != hashlib.sha256(original[rel].encode()).hexdigest():
            if rel not in writable:
                raise Refusal(4, "a non-writable file was modified")
            try:
                replacements.append([rel, data.decode("utf-8")])
            except UnicodeDecodeError as exc:
                raise Refusal(4, "modified file is not UTF-8") from exc
    if seen != set(original):
        raise Refusal(4, "a bundle file was deleted")
    return replacements


def _obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def summarise_trace(text: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Content-free summaries: tool names and sizes, never file contents or prompts."""
    events: list[dict[str, Any]] = []
    final: dict[str, Any] | None = None
    if len(text) > MAX_TRACE_BYTES:
        raise Refusal(4, "anvil trace too large")
    for number, line in enumerate(text.splitlines(), 1):
        try:
            e = json.loads(line)
            kind, data = e["type"], e["data"]
            if not isinstance(kind, str) or not isinstance(data, dict):
                raise TypeError
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            raise Refusal(4, f"anvil trace line {number} is invalid") from exc
        if kind == "run_started":
            summary = f"prompt_version={data.get('prompt_version')} model={e.get('model')}"
        elif kind == "model_response":
            raw_calls = data.get("tool_calls")
            calls = (
                [c.get("name") for c in raw_calls if isinstance(c, dict)]
                if isinstance(raw_calls, list)
                else []
            )
            summary = f"turn={data.get('turn')} tool_calls={calls}"
        elif kind == "tool_call":
            args = _obj(data.get("arguments"))
            summary = f"{data.get('name')} arg_keys={sorted(args)}"
        elif kind == "tool_result":
            out = str(data.get("output", ""))
            digest = hashlib.sha256(out.encode()).hexdigest()[:12]
            summary = (
                f"{data.get('name')} ok={data.get('ok')} bytes={len(out.encode())} sha256={digest}"
            )
        elif kind == "run_finished":
            final = data
            s = _obj(data.get("summary"))
            summary = (
                f"status={data.get('status')} turns={data.get('turns')} "
                f"model_calls={s.get('model_calls')} tool_calls={s.get('tool_calls')} "
                f"tool_errors={s.get('tool_errors')} cost_status={s.get('cost_status')}"
            )
        else:
            continue  # model_request carries full prompts and file text: dropped on purpose
        events.append({"kind": f"anvil:{kind}"[:32], "summary": redact(summary)})
    if final is None:
        raise Refusal(4, "anvil trace has no run_finished event")
    return events, final


def provenance() -> dict[str, Any]:
    try:
        data = json.loads(PROVENANCE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"error": "provenance file missing or invalid"}
    keep = ("anvil_revision", "source_sha256", "source_dirty", "model_mode", "built_with")
    return {k: data[k] for k in keep if k in data}


def run_anvil(workspace: Path, trace: Path, timeout_s: int) -> subprocess.CompletedProcess[str]:
    exe = shutil.which("anvil")
    argv = [exe, "--workspace", str(workspace), "--trace", str(trace)] if exe else None
    if argv is None:
        raise Refusal(2, "anvil is not installed in this image")
    env = {k: os.environ[k] for k in CLEAN_ENV_KEYS if k in os.environ}  # no PG_PROXY_*, no keys
    env["HOME"] = str(workspace.parent)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        return subprocess.run(
            argv,
            cwd=workspace.parent,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise Refusal(3, f"anvil timed out after {timeout_s}s") from exc


def run(stdin_text: str, marker: str) -> str:
    plan = validate_bundle(stdin_text)
    task = plan["task"]
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="pg-anvil-") as tmp:
        base = Path(tmp)
        workspace, trace = base / "ws", base / "trace.jsonl"
        workspace.mkdir()
        materialise(workspace, task["files"])
        done = run_anvil(workspace, trace, plan["timeout_s"])
        if done.returncode != 0:
            raise Refusal(3, f"anvil exited {done.returncode}: {redact(done.stderr[-300:])}")
        try:
            trace_text = trace.read_text(encoding="utf-8")
        except OSError as exc:
            raise Refusal(4, "anvil wrote no trace") from exc
        events, final = summarise_trace(trace_text)
        replacements = scan_workspace(workspace, task["files"], set(task["writable_paths"]))
    if final.get("status") != "completed":
        raise Refusal(3, f"anvil run status {final.get('status')!r}")
    prov = provenance()
    head = {"kind": "provenance", "summary": redact(json.dumps(prov, sort_keys=True))}
    process = {
        "kind": "process",
        "summary": f"anvil exit=0 seconds={time.monotonic() - started:.2f} "
        f"edits={len(replacements)} model_mode=mock "
        f"outcome={'patch' if replacements else 'no_edit_unresolved'}",
    }
    line = marker + json.dumps(
        {"replacements": replacements, "trace": [head, *events, process]}, separators=(",", ":")
    )
    return line


def main() -> int:
    marker = os.environ.get("PG_AGENT_MARKER", "")
    if not marker:
        print("PG_AGENT_MARKER is required", file=sys.stderr)
        return 2
    raw = sys.stdin.read(MAX_BUNDLE + 1)
    try:
        if len(raw) > MAX_BUNDLE:
            raise Refusal(5, "bundle too large")
        line = run(raw, marker)
    except Refusal as exc:
        print(f"anvil-pg-adapter: {exc.message}", file=sys.stderr)
        return exc.code
    print(line, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
