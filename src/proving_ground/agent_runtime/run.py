"""Agent-side adapters, run INSIDE the agent container (stdlib only; shipped via ``python -c``).

Adapter contract (the same for mock, naive and Anvil):
  stdin   one JSON bundle: {"task": {task_id, issue, files, writable_paths}, "seed", "attempt_no",
          "config"}. The scorer and its tests are never included.
  env     PG_PROXY_URL / PG_PROXY_TOKEN (short-lived, trial-scoped), PG_AGENT_MARKER, PG_ATTEMPT_NO.
          No provider key exists in the container.
  stdout  exactly one line: the PG_AGENT_MARKER env value verbatim, then JSON
          {"replacements": [[path, content], ...], "trace": [{"kind", "summary"}, ...]}
          or, instead of replacements, the versioned diff form
          {"patch": {"format": "pg-unified-diff/1", "diff": "<unified diff>"}, "trace": [...]}
          (strict grammar and limits: docs/ADAPTERS.md; the host applies it, never the agent).
          Everything else on stdout/stderr is untrusted, bounded log text.
  exit    0 on a produced patch (possibly empty); nonzero otherwise.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any


def build_prompt(task: dict[str, Any]) -> str:
    """Deterministic prompt; the host imports this to build replay cassettes."""
    parts = [
        f"Task {task['task_id']}.",
        "Issue:",
        task.get("issue") or "(no issue text)",
        "Editable files (reply with the complete new content of each file you change):",
    ]
    for path in task["writable_paths"]:
        parts.append(f'<file path="{path}">\n{task["files"][path]}</file>')
    return "\n".join(parts)


def chat(prompt: str, model: str, max_tokens: int) -> tuple[int, dict[str, Any]]:
    request = urllib.request.Request(
        os.environ["PG_PROXY_URL"].rstrip("/") + "/v1/chat/completions",
        data=json.dumps(
            {
                "model": model,
                "max_tokens": max_tokens,
                "messages": [{"role": "user", "content": prompt}],
            }
        ).encode(),
        headers={
            "Authorization": "Bearer " + os.environ["PG_PROXY_TOKEN"],
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def emit(replacements: list[Any], trace: list[Any]) -> int:
    print(
        os.environ["PG_AGENT_MARKER"]
        + json.dumps({"replacements": replacements, "trace": trace}, separators=(",", ":")),
        flush=True,
    )
    return 0


def emit_diff(diff: str, trace: list[Any]) -> int:
    patch = {"format": "pg-unified-diff/1", "diff": diff}
    print(
        os.environ["PG_AGENT_MARKER"]
        + json.dumps({"patch": patch, "trace": trace}, separators=(",", ":")),
        flush=True,
    )
    return 0


def parse_files(text: str, writable: list[str]) -> list[Any]:
    found = re.findall(r'<file path="([^"]+)">\n?(.*?)</file>', text, re.S)
    return [[path, content] for path, content in found if path in writable]


def mock(bundle: dict[str, Any]) -> int:
    task, config = bundle["task"], bundle["config"]
    attempt = str(bundle["attempt_no"])
    fault = config.get("faults", {}).get(attempt) or config.get("faults", {}).get("*")
    trace = [{"kind": "note", "summary": f"mock agent attempt {attempt}"}]
    if fault == "crash":
        print("mock crash", file=sys.stderr)
        return 3
    if fault == "hang":
        time.sleep(3600)
    if fault == "overspend":
        while True:
            status, _ = chat("burn " * 50, config.get("model", "mock-model"), 1000)
            if status != 200:
                print(f"proxy refused with {status}", file=sys.stderr)
                return 4
    for i in range(config.get("llm_calls", 0)):
        status, body = chat(
            f"ping {i}", config.get("model", "mock-model"), config.get("max_tokens", 16)
        )
        trace.append({"kind": "llm", "summary": f"call {i} -> {status}"})
        if status != 200:
            return 4
    diff = config.get("diffs", {}).get(task["task_id"])
    if diff is not None:  # scripted unified-diff submission (config.diffs: {task_id: diff text})
        return emit_diff(diff, trace)
    return emit(config.get("patches", {}).get(task["task_id"], []), trace)


def naive(bundle: dict[str, Any]) -> int:
    task, config = bundle["task"], bundle["config"]
    status, body = chat(
        build_prompt(task), config.get("model", "mock-model"), config.get("max_tokens", 512)
    )
    if status != 200:
        print(f"proxy refused with {status}", file=sys.stderr)
        return 4
    text = body["choices"][0]["message"]["content"]
    return emit(
        parse_files(text, task["writable_paths"]),
        [
            {
                "kind": "llm",
                "summary": "single-shot rewrite request",
                "tokens": body.get("usage", {}).get("total_tokens", 0),
            }
        ],
    )


def main() -> int:
    bundle = json.loads(sys.stdin.read())
    adapter = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("PG_ADAPTER", "mock")
    return {"mock": mock, "naive": naive}[adapter](bundle)


if __name__ == "__main__":
    raise SystemExit(main())
