# Proving Ground

**Proving Ground is a self-hosted evaluation platform for measuring coding-agent changes with paired runs.**

The platform includes a PostgreSQL API and leased workers, a budget proxy with offline cassette replay,
artifact retention, a dashboard, a management CLI, paired comparisons, CI gates, and human failure
annotations. The supported end-to-end evaluation path uses synthetic tasks. Imported suite plans can be
bound to pinned inputs, but execution of those plans is still pending. The platform has no published live
agent benchmark results.

- [Platform runtime and synthetic demo](docs/PLATFORM.md)
- [Failure annotations and calibration](docs/ANNOTATIONS.md)
- [Release audit at pinned revisions](docs/RELEASE_AUDIT.md)

## Standalone controls and SQLite evidence

Inspect persisted run evidence with:

```powershell
uv run proving-ground summary --store artifacts/evidence.db --run-id RUN_ID
```

`controls --store` prints the run ID to stderr before execution and saves all three planned
trials first. If scoring is interrupted, completed results remain recorded and unfinished
trials remain visible as pending. Summary rejects unknown runs and missing databases.

## Run the local checks

Install [uv](https://docs.astral.sh/uv/), then run from this folder:

```powershell
uv sync --locked --python 3.12
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run mypy src
```

For actual scorer controls, start a Linux Docker engine and pre-pull the image:

```powershell
docker pull python:3.12-slim
uv run proving-ground controls --output artifacts/controls.json
$env:PG_DOCKER_TESTS = '1'
uv run pytest -q -m docker
```

Report rows include per-test outcomes (`cases`) and the scorer runner hash; a task resolves only when every case passes and the exit code is 0. Pass `--store PATH` to also append the run to a SQLite evidence store (trials, append-only attempts, one terminal result per trial). The CLI returns nonzero when controls fail or infrastructure is unavailable. Reports are created exclusively: choose a new output filename for another run. Gold must pass; empty and bad submissions must fail. These are synthetic controls, not benchmark scores. The default image tag is mutable; use `--image python@sha256:...` to pin an image for recorded experiments.

This slice accepts allowlisted full-file replacements rather than general unified diffs. It executes submitted Python only inside Docker. The containers use resource limits, read-only mounts/root filesystem, a non-root UID, no network, and dropped capabilities, following the [Docker run reference](https://docs.docker.com/reference/cli/docker/container/run/). Docker is a development boundary, not a validated hostile-code isolation guarantee. Public/untrusted workloads remain gated on runtime validation and hardening.

See [early implementation notes](docs/PROJECT_STATUS.md) and the [contribution workflow](CONTRIBUTING.md).

### Task manifests

`uv run proving-ground export-task` prints the bundled task as a version-one JSON manifest.
`uv run proving-ground validate-task --task path/to/task.json` validates a manifest without
executing its scorer and prints its content hash. UTF-8 files (with or without BOM) are accepted.
The manifest contains `schema_version: 1` and a `task` object with `task_id`, `suite_version`,
`files` (relative path to source text), `writable_paths`, and `scorer` (trusted Python source).
Unknown fields, duplicate JSON keys, unsafe paths, incorrect types, and manifests over 1 MB
are rejected. File ordering does not change task identity. These manifests are for trusted synthetic
tasks. The separate platform suite-binding workflow is documented in [Platform runtime](docs/PLATFORM.md).

Control reports embed the complete task manifest, so the reported task hash can be recomputed.
An existing report path is rejected before the scorer starts. An interruption can still leave
an incomplete standalone control report.

Agent evaluation should be as reproducible and reviewable as a code change. Proving Ground runs versioned agents against versioned task suites, captures trial outcomes and traces, compares changes on the same tasks and seeds, and can gate a pull request when the evidence supports a regression.

## Start here

1. [Project context](docs/PROJECT_CONTEXT.md) — purpose, thesis, system shape, and scope.
2. [Requirements](docs/REQUIREMENTS.md) — contracts, safety boundaries, and acceptance criteria.
3. [Agent context](AGENTS.md) — instructions and current handoff for future work.
4. [Prerequisites](docs/PREREQUISITES.md) — learning sequence with small understanding checks.
5. [Roadmap](docs/ROADMAP.md) — gated plan from foundations to a credible release.
6. [Portfolio and evidence](docs/PORTFOLIO.md) — demo, proof artifacts, interview framing, and honest resume templates.

## The question

When an agent changes, did it actually improve at solving coding tasks, at what cost, and how certain is that conclusion?

The project compares agent versions on the same tasks and seeds, reports paired outcomes and uncertainty, captures why trials failed, and makes regression gates depend on declared evidence. A small or noisy benchmark must say when it cannot detect a modest change.

## The portfolio angle

Proving Ground combines agent evaluation with practical platform engineering: sandboxed execution, durable worker leases, budget enforcement, trace capture, paired statistics, task-flakiness analysis, and CI integration. The compelling result is a reproducible agent change review that shows which tasks changed, how much it cost, and whether the signal is strong enough to act on.

It is the measurement layer in the proposed portfolio story: **Anvil builds/runs the coding agent, Proving Ground measures agent changes, and Loom may later orchestrate long-running evaluation workflows.** These integrations are future plans until the other projects expose stable contracts and are actually connected.

## Scope at a glance

- **First prove the harness:** synthetic suite, mock agent, known-good patches, empty-patch negative control, isolated scoring, and replayable result artifacts.
- **Then evaluate real coding agents:** a small pinned benchmark subset and pluggable adapters, including Anvil when available.
- **Make comparisons useful:** paired task/seed outcomes, intervals, minimum detectable effect, cost, flakiness, and per-task trajectory links.
- **Add pull-request gating last:** only after the suite, scorer, statistics, budget accounting, and failure modes are validated.

Read [the roadmap](docs/ROADMAP.md) for later milestones and the [release audit](docs/RELEASE_AUDIT.md) for evidence at its pinned revisions.

> Budgets are enforced by an internal ledger with conservative accounting; this is not a billing guarantee. See `docs/PLATFORM.md` (Budget enforcement vs. billing guarantee).
