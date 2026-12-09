# ruff: noqa: E501
"""Proving Ground CI helper: cache identity, event checks, gate flow, verdict rendering, PR comment.

Standard library only. It never executes repository code: the candidate is evaluated by the
Proving Ground service in its own sandboxes; this script only sends identifiers and reads JSON.
"""

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

IDENTITY_VERSION = 1
MARKER = "<!-- proving-ground-gate -->"
SAFE_EVENTS = {"pull_request", "push", "workflow_dispatch", "merge_group", "schedule"}
SHA40 = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$|^sha256:[0-9a-f]{64}$")


class ActionError(Exception):
    """Invalid input or a refused operation; message is safe to print."""


# ---------- immutable cache identity ----------
def _need(cond: bool, msg: str) -> None:
    if not cond:
        raise ActionError(msg)


def cache_identity(spec: Any, side: str) -> str:
    """Content identity: hash of everything that can change a run's result.

    Mutable references are rejected. Malformed nested input raises ActionError, never a raw
    TypeError. This is NOT a request ID: see request_id().
    """
    try:
        return _cache_identity(spec, side)
    except (TypeError, AttributeError, KeyError, ValueError, RecursionError):
        raise ActionError("spec is malformed or contains non-JSON or non-finite values") from None


def request_id(kind: str, *parts: str) -> str:
    """Idempotency key for one service request. Distinct kinds and parts never collide."""
    return hashlib.sha256(json.dumps([kind, *parts], separators=(",", ":")).encode()).hexdigest()


def _cache_identity(spec: dict[str, Any], side: str) -> str:
    _need(side in {"base", "candidate"}, "side must be base or candidate")
    _need(isinstance(spec, dict), "spec must be a JSON object")
    suite = spec.get("suite")
    _need(isinstance(suite, dict), "suite must be an object")
    for key in ("suite_id", "version", "hash"):
        _need(isinstance(suite.get(key), str) and suite[key], f"suite.{key} is required")
    _need(bool(SHA256.match(suite["hash"])), "suite.hash must be a 64-character sha256 hex digest")
    tasks = spec.get("task_hashes")
    _need(isinstance(tasks, list) and bool(tasks), "task_hashes: non-empty list")
    _need(
        all(isinstance(t, str) and SHA256.match(t) for t in tasks), "task_hashes must be sha256 hex"
    )
    _need(len(set(tasks)) == len(tasks), "task_hashes must be unique")
    seeds = spec.get("seeds")
    _need(isinstance(seeds, list) and bool(seeds), "seeds: non-empty list")
    _need(all(type(s) is int and s >= 0 for s in seeds), "seeds must be non-negative integers")
    _need(len(set(seeds)) == len(seeds), "seeds must be unique")
    budgets = spec.get("budgets")
    _need(isinstance(budgets, dict) and bool(budgets), "budgets must be a non-empty object")
    _need(
        all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0
            for v in budgets.values()
        ),
        "budgets must be finite positive numbers",
    )
    for key in ("scorer_version", "analysis_version"):
        _need(isinstance(spec.get(key), str) and spec[key], f"{key} is required")
    digests = spec.get("image_digests")
    _need(
        isinstance(digests, list)
        and digests
        and all(isinstance(d, str) and DIGEST.search(d) for d in digests),
        "image_digests must be pinned by sha256 digest, not by tag",
    )
    agents = spec.get("agents")
    _need(
        isinstance(agents, dict) and isinstance(agents.get(side), dict),
        f"agents.{side} is required",
    )
    agent = agents[side]
    _need(
        bool(SHA40.match(str(agent.get("git_sha", "")))),
        f"agents.{side}.git_sha must be a full commit hash",
    )
    _need(isinstance(agent.get("config"), dict), f"agents.{side}.config is required")
    _need(
        isinstance(agent.get("image_digest", ""), str)
        and DIGEST.search(agent.get("image_digest", "")) is not None,
        f"agents.{side}.image_digest must be pinned by sha256 digest",
    )
    body = {
        "identity_version": IDENTITY_VERSION,
        "suite": suite,
        "task_hashes": sorted(tasks),
        "seeds": sorted(seeds),
        "budgets": budgets,
        "scorer_version": spec["scorer_version"],
        "analysis_version": spec["analysis_version"],
        "image_digests": sorted(digests),
        "agent": agent,
    }
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


# ---------- event boundary ----------
def check_event(mode: str, event_name: str, event: dict[str, Any], token: str, post: bool) -> str:
    """Return 'ok' or raise. Fork PRs and privileged events never reach evaluation."""
    if mode == "evaluate":
        _need(
            event_name in SAFE_EVENTS,
            f"Refusing to evaluate on '{event_name}': it can run with write "
            "access and secrets on untrusted code. Use pull_request, push or workflow_dispatch.",
        )
        pr = event.get("pull_request") or {}
        head = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
        base = ((pr.get("base") or {}).get("repo") or {}).get("full_name")
        if pr and head != base:
            return (
                "skip-fork"  # secrets are not available to fork PRs; do not try to work around that
            )
        return "ok"
    _need(mode == "post", "unknown mode")
    _need(post, "Posting is off. Set post-comment to true to allow it.")
    _need(bool(token), "Posting needs an explicit github-token with pull-requests: write.")
    _need(
        event_name in {"pull_request", "workflow_run"},
        "Comments are only posted from pull_request or workflow_run.",
    )
    pr = event.get("pull_request") or {}
    if event_name == "pull_request":
        head = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
        base = ((pr.get("base") or {}).get("repo") or {}).get("full_name")
        _need(
            head == base,
            "Fork pull requests have a read-only token. Post from a workflow_run workflow instead.",
        )
    return "ok"


# ---------- service client ----------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would forward the Authorization header to wherever it points."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def check_url(url: str, what: str, allow_local: bool = False) -> str:
    """https only, no credentials, query or fragment in the URL; http only for explicit localhost."""
    try:
        u = urllib.parse.urlparse(url)
        host, _ = u.hostname, u.port
    except ValueError:
        raise ActionError(f"{what} is not a valid URL") from None
    local = allow_local and host in {"localhost", "127.0.0.1"}
    _need(u.scheme == "https" or (u.scheme == "http" and local), f"{what} must use https")
    _need(bool(host) and "@" not in u.netloc, f"{what} must not contain credentials")
    _need(
        not (u.query or u.fragment or u.params or re.search(r"[\s\\]", url)),
        f"{what} must be a plain URL",
    )
    return url.rstrip("/")


class Client:
    def __init__(
        self, base_url: str, token: str, timeout: float = 30, allow_local: bool = False
    ) -> None:
        self.base = check_url(base_url, "api-url", allow_local)
        self.token, self.timeout = token, timeout

    def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        req = urllib.request.Request(
            self.base + path,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with _OPENER.open(req, timeout=self.timeout) as res:
                data = json.loads(res.read(5_000_000))
        except urllib.error.HTTPError as exc:
            raise ActionError(f"{method} {path} failed with HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, ValueError):
            raise ActionError(
                f"{method} {path} failed: service unreachable or sent invalid JSON"
            ) from None
        _need(
            isinstance(data, dict) and data.get("schema_version") == 1,
            "service sent an unsupported schema_version",
        )
        return data


def evaluate(
    client: Client,
    spec: dict[str, Any],
    policy_id: str,
    timeout_s: float = 3600,
    poll_s: float = 10,
    sleep=time.sleep,
    invocation_id: str | None = None,
) -> dict[str, Any]:
    """Reuse a finished base run by content, start a fresh candidate run, compare and gate.

    Idempotency: the base run's request ID is its content identity, so any workflow reuses a
    finished base. The candidate's request ID is scoped to this invocation (content identity plus
    invocation_id), so a repeated evaluation of an identical spec starts a new run while a retry
    of the same invocation returns the same run. The comparison's request ID covers the actual
    run IDs selected, so it can never return a comparison made against different runs.
    """
    invocation = invocation_id or uuid.uuid4().hex
    _need(bool(re.fullmatch(r"[\w.:/-]{1,200}", invocation)), "invocation id has unsafe characters")
    keys = {side: cache_identity(spec, side) for side in ("base", "candidate")}
    request_ids = {
        "base": keys["base"],
        "candidate": request_id("candidate-run", keys["candidate"], invocation),
    }
    ids = {}
    for side in ("base", "candidate"):
        run = client.call(
            "POST",
            "/v1/runs",
            {
                "client_request_id": request_ids[side],
                "cache_identity": keys[side],
                "reuse_completed": side == "base",
                "agent": spec["agents"][side],
                "suite": spec["suite"],
                "task_hashes": spec["task_hashes"],
                "seeds": spec["seeds"],
                "budgets": spec["budgets"],
                "scorer_version": spec["scorer_version"],
                "analysis_version": spec["analysis_version"],
            },
        )
        ids[side] = run["run_id"]
    deadline = time.monotonic() + timeout_s
    for side, run_id in ids.items():
        while True:
            status = client.call("GET", f"/v1/runs/{urllib.parse.quote(run_id)}")["status"]
            if status == "completed":
                break
            _need(
                status in {"queued", "running"},
                f"{side} run ended as '{status}'; no verdict can be given",
            )
            _need(
                time.monotonic() < deadline, "Timed out waiting for runs; no verdict can be given"
            )
            sleep(poll_s)
    comp = client.call(
        "POST",
        "/v1/comparisons",
        {
            "client_request_id": request_id(
                "comparison", ids["base"], ids["candidate"], keys["base"], keys["candidate"]
            ),
            "base_run_id": ids["base"],
            "candidate_run_id": ids["candidate"],
        },
    )
    gate = client.call(
        "POST", "/v1/gates/check", {"comparison_id": comp["comparison_id"], "policy_id": policy_id}
    )
    return {
        **gate,
        "comparison_id": comp["comparison_id"],
        "base_run_id": ids["base"],
        "candidate_run_id": ids["candidate"],
        "invocation_id": invocation,
    }


# ---------- verdict rendering ----------
def _txt(value: Any, limit: int = 300) -> str:
    """Neutralise data for a GitHub comment: no HTML, mentions, links or markdown control."""
    s = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", str(value))[:limit]
    s = re.sub(r"[<>`\[\]|]", " ", s).replace("@", "@\u200b").replace("://", ":\u200b//")
    return s.replace("\n", " ")


def _pts(x: Any) -> str:
    return "n/a" if not isinstance(x, (int, float)) else f"{x * 100:+.1f} points"


def validate_verdict(v: dict[str, Any]) -> None:
    _need(
        isinstance(v, dict) and v.get("schema_version") == 1, "verdict: unsupported schema_version"
    )
    _need(
        v.get("verdict") in {"pass", "fail", "inconclusive"},
        "verdict must be pass, fail or inconclusive",
    )
    _need(isinstance(v.get("reasons"), list) and v["reasons"], "verdict needs at least one reason")
    _need(isinstance(v.get("policy"), dict) and v["policy"].get("id"), "verdict needs a policy")
    est = v.get("estimate") or {}
    _need(
        all(isinstance(est.get(k), (int, float)) for k in ("diff", "low", "high")),
        "verdict needs an estimate",
    )


def render(v: dict[str, Any], dashboard_url: str = "", synthetic_ok: bool = False) -> str:
    validate_verdict(v)
    _need(
        synthetic_ok or not v.get("synthetic"),
        "Refusing to render synthetic fixture data as a real result",
    )
    label = {"pass": "Pass", "fail": "Fail", "inconclusive": "Inconclusive"}[v["verdict"]]
    est, mde, cost = v["estimate"], v.get("mde") or {}, v.get("cost") or {}
    lines = [MARKER, f"### Agent regression gate: {label}", ""]
    if v.get("synthetic"):
        lines += ["> Sample data from a fixture, not an evaluation result.", ""]
    lines += [f"- {_txt(r)}" for r in v["reasons"][:10]]
    lines += [
        "",
        f"Change in pass probability: {_pts(est['diff'])} "
        f"({est.get('level', 0.95) * 100:.0f}% interval {_pts(est['low'])} to {_pts(est['high'])}), "
        f"{_txt(v.get('n_pairs', 'unknown'))} paired trials.",
    ]
    if mde.get("value") is not None:
        lines.append(
            f"Smallest change this suite can reliably detect: about {abs(mde['value']) * 100:.0f} points "
            f"({_txt(mde.get('assumptions', 'assumptions not stated'))})."
        )
    if cost.get("delta_per_resolved_usd") is not None:
        lines.append(f"Cost per resolved task changed by ${cost['delta_per_resolved_usd']:+.3f}.")
    flips = v.get("flips") or []
    if flips:
        lines += ["", "Tasks that flipped:"] + [
            f"- {_txt(f.get('task_id'))}: {'fixed' if f.get('direction') == 'fixed' else 'broken'} by the candidate"
            for f in flips[:20]
        ]
    lines += [
        "",
        f"Policy {_txt(v['policy']['id'])} v{_txt(v['policy'].get('version', '?'))}; "
        f"thresholds {_txt(json.dumps(v['policy'].get('thresholds', {}), sort_keys=True))}.",
    ]
    if dashboard_url:
        base = check_url(dashboard_url, "dashboard-url")
        lines.append(
            f"Full evidence: {base}/#/compare/{urllib.parse.quote(str(v.get('comparison_id', '')))}"
        )
    return "\n".join(lines) + "\n"


def exit_code(verdict: str, inconclusive: str = "fail") -> int:
    return {"pass": 0, "fail": 1}.get(verdict, 0 if inconclusive == "neutral" else 2)


def post_comment(
    repo: str, pr: int, body: str, token: str, api: str = "https://api.github.com"
) -> None:
    _need(
        re.fullmatch(r"[\w.-]+/[\w.-]+", repo) is not None and pr > 0,
        "invalid repository or pull request number",
    )

    def gh(method: str, url: str, data: dict[str, Any] | None = None) -> Any:
        req = urllib.request.Request(
            url,
            method=method,
            data=None if data is None else json.dumps(data).encode(),
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        )
        try:
            with _OPENER.open(req, timeout=30) as res:
                return json.loads(res.read() or b"null")
        except urllib.error.HTTPError as exc:
            raise ActionError(f"GitHub API {method} failed with HTTP {exc.code}") from None

    base = f"{api}/repos/{repo}/issues"
    existing = next(
        (c for c in gh("GET", f"{base}/{pr}/comments?per_page=100") if MARKER in c.get("body", "")),
        None,
    )
    if existing:
        gh("PATCH", f"{base}/comments/{existing['id']}", {"body": body})
    else:
        gh("POST", f"{base}/{pr}/comments", {"body": body})


def default_invocation(env: Any) -> str | None:
    """One GitHub job attempt = one invocation; a re-run attempt starts a fresh candidate."""
    parts = [
        env.get(k)
        for k in ("GITHUB_REPOSITORY", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB")
    ]
    return "/".join(parts) if all(parts) else None  # None: evaluate() makes a random one


# ---------- CLI ----------
def _load(path: str) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ActionError(f"cannot read {path}: {exc}") from None


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("identity")
    a.add_argument("--spec", required=True)
    a.add_argument("--side", required=True)
    a = sub.add_parser("check-event")
    a.add_argument("--mode", required=True)
    a = sub.add_parser("evaluate")
    a.add_argument("--spec", required=True)
    a.add_argument("--policy", required=True)
    a.add_argument("--api-url", required=True)
    a.add_argument("--out", required=True)
    a.add_argument("--timeout-s", type=float, default=3600)
    a = sub.add_parser("render")
    a.add_argument("--verdict", required=True)
    a.add_argument("--out")
    a.add_argument("--dashboard-url", default="")
    a.add_argument("--inconclusive", choices=["fail", "neutral"], default="fail")
    a.add_argument("--allow-synthetic", action="store_true")
    a = sub.add_parser("post")
    a.add_argument("--verdict", required=True)
    a.add_argument("--dashboard-url", default="")
    a.add_argument("--pr-number", type=int, default=0)
    args = p.parse_args(argv)
    env = os.environ
    try:
        if args.cmd == "identity":
            print(cache_identity(_load(args.spec), args.side))
        elif args.cmd == "check-event":
            event = _load(env["GITHUB_EVENT_PATH"]) if env.get("GITHUB_EVENT_PATH") else {}
            print(
                check_event(
                    args.mode,
                    env.get("GITHUB_EVENT_NAME", ""),
                    event,
                    env.get("GITHUB_TOKEN_INPUT", ""),
                    env.get("PG_POST_COMMENT") == "true",
                )
            )
        elif args.cmd == "evaluate":
            token = env.get("PG_API_TOKEN", "")
            _need(bool(token), "PG_API_TOKEN is not set")
            verdict = evaluate(
                Client(args.api_url, token),
                _load(args.spec),
                args.policy,
                args.timeout_s,
                invocation_id=default_invocation(env),
            )
            Path(args.out).write_text(json.dumps(verdict, indent=2), encoding="utf-8")
            print(f"verdict: {verdict.get('verdict')}")
        elif args.cmd == "render":
            v = _load(args.verdict)
            md = render(v, args.dashboard_url, args.allow_synthetic)
            if args.out:
                Path(args.out).write_text(md, encoding="utf-8")
            print(md)
            return exit_code(v["verdict"], args.inconclusive)
        elif args.cmd == "post":
            event = _load(env["GITHUB_EVENT_PATH"]) if env.get("GITHUB_EVENT_PATH") else {}
            check_event(
                "post",
                env.get("GITHUB_EVENT_NAME", ""),
                event,
                env.get("GITHUB_TOKEN_INPUT", ""),
                env.get("PG_POST_COMMENT") == "true",
            )
            pr = args.pr_number or int((event.get("pull_request") or {}).get("number", 0))
            post_comment(
                env.get("GITHUB_REPOSITORY", ""),
                pr,
                render(_load(args.verdict), args.dashboard_url),
                env["GITHUB_TOKEN_INPUT"],
            )
    except ActionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3
    except (KeyError, TypeError, AttributeError):
        print("error: the service sent a response this action cannot read", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
