# Anvil adapter (optional, local, mock mode only) — requirement F7

Bridges Proving Ground's `anvil` agent adapter to a locally built image of the real Anvil CLI. It
is **optional**: nothing in the platform imports this directory, and no image is published.

What it is not: an agent benchmark, a model comparison or evidence that Anvil can fix bugs. The
Anvil revision below has no editing tool in its default mode and no model: its scripted mock lists
the workspace and reads `README.md`, then stops. Against any task the correct, expected outcome is
**an empty patch, scored unresolved**. That is a valid result and is reported as such.

## Pieces

| File | Purpose |
|---|---|
| `anvil_pg_adapter.py` | stdlib wrapper installed as `anvil-pg-adapter`; speaks the contract in `docs/ADAPTERS.md` |
| `build_image.py` | optional local build from an **explicit** Anvil checkout path into a temporary Docker context |
| `Dockerfile`, `.dockerignore` | image recipe and context exclusions (`.git`, `.env*`, `.anvil`, `*.sqlite`, `*.jsonl`, venvs, tests, docs) |
| `fixtures/bundle.json` | tiny synthetic bundle for smoke tests |
| `tests/test_anvil_adapter.py` | unit tests plus Docker smoke (skips if the image is absent) |

Only the wrapper, recipe and one tiny fixture are committed. Anvil's source and any trace stay out
of this repository.

## Build and run (this machine)

```sh
python adapters/anvil/build_image.py --anvil-src "<path to Anvil git checkout>" --manifest anvil-build.json
```

The build reads Anvil read-only, refuses uncommitted package files (unless `--allow-dirty`, then
recorded) and secret-looking tracked files, copies only tracked `src/anvil/**`, `pyproject.toml`,
`README.md`, runs `pip install` of that package inside the image, and writes a **new** manifest
(never overwrites): Anvil revision, `source_sha256`, model mode, `image_id`, base image id and
wrapper hash. The image id cannot be inside the image it names, so take it from the manifest or
`docker image inspect`.

**Source boundary.** Every selected file is checked before reading, hashing and again when copied:
git-tracked symlinks (mode 120000), a symlink or Windows reparse point anywhere on the path
(including a parent directory), anything resolving outside the explicit source root and anything
that is not a regular file is refused, and files are opened with `O_NOFOLLOW` where available. Only
package files are copied into the temporary context, so a link cannot pull in outside bytes.

**Hash equals bytes.** Each selected file is read once into a snapshot; `source_sha256` is computed
from that snapshot and the same bytes are written to the context, which is re-hashed before Docker
runs (mismatch = build refused). The Anvil `HEAD` and package dirtiness are re-checked after the
read; if they moved, the build fails instead of recording a mixed state. `source_dirty` is the
state at the start and is only accepted with `--allow-dirty`.

**Base image.** `--base-image` (default `python:3.12-slim`, never pulled) is resolved to its local
image id; that exact id is given a private tag and passed as `--build-arg BASE_IMAGE=...` to the
Dockerfile's `ARG BASE_IMAGE`/`FROM ${BASE_IMAGE}`. After the build the tag must still point at the
same id, and the built image's layers must start with the base's layers, otherwise the build fails.
The manifest's `image_id` is read from `docker build --iidfile`, not from the mutable output tag. Register the agent with the immutable id, not a tag:

```json
{"name": "anvil-mock", "version": "1", "adapter": "anvil", "image": "sha256:<image_id>",
 "model": "anvil-mock-scripted-v1", "source_revision": "<anvil_revision>",
 "config": {"command": ["anvil-pg-adapter"], "model_mode": "mock"}}
```

`config.command` is optional: `sandbox.agent_command` defaults it to `anvil-pg-adapter`, as `docs/ADAPTERS.md`
documents (this was a mismatch before #18; `tests/test_sandbox_command.py` pins the default).
Allowed config keys are `command`, `model_mode` (only `mock`) and `timeout_s` (1..600); anything
else, including a hosted `model`, is refused with exit 6.

## What the wrapper does

1. Validates the stdin bundle (bounded, safe relative paths, `writable_paths` ⊆ `files`). Any task
   key beyond `task_id, issue, files, writable_paths` — e.g. a scorer or tests field — is refused
   (exit 5) rather than ignored, so a platform leak is loud.
2. Writes only the bundle's files into a private temp workspace, runs `anvil --workspace W --trace T`
   with a minimal environment (no `PG_PROXY_*`, no provider keys), no stdin, no `--model`, no
   `--task`; the issue text is never passed to Anvil (the mock ignores tasks anyway).
3. Diffs the workspace against the bundle. Edits to writable files become replacements; any edit to
   a read-only file, new or deleted file, symlink or non-UTF-8 content is a violation (exit 4).
4. Turns Anvil's JSONL trace into content-free summaries (tool names, argument keys, byte counts,
   a 12-char hash of each tool output, run status/usage), drops `model_request` events (they carry
   prompts and file text), redacts secret-shaped text, and prepends a `provenance` event and
   appends a `process` event (`outcome=no_edit_unresolved|patch`). The platform applies its own
   redaction and bounds again.

Exit codes: 0 ok, 2 environment, 3 Anvil failed/timed out/not `completed`, 4 invalid Anvil output
or workspace violation, 5 invalid bundle, 6 unsupported config. Nonzero exits print one reason on
stderr and **no result line**.

## Isolation

Container flags are the platform's (`sandbox.run_agent`): read-only root, user 65534, all
capabilities dropped, `no-new-privileges`, memory/CPU/PID caps, 32 MiB `noexec` tmpfs, no host
mounts, no network (the mock needs none). `tests/test_anvil_adapter.py::test_container_isolation…`
checks uid, read-only root, no network and the absence of a provider key inside the real image.

## Evidence (local, 2026-12-09; not CI-reproducible)

* Anvil `28059af9e727b59d4487c93ea4daec97689d303b`, clean tree, `source_sha256`
  `ae9320eb…b48ad`, model mode `mock/scripted-v1`, base `python:3.12-slim`
  (`sha256:5b5fe805…c15016`), image `sha256:c02c87c1…2a08` (latest rebuild; same `source_sha256`),
  wrapper `7d2d1297…963ee`.
* `pytest tests/test_anvil_adapter.py`: Windows 73 passed, 5 skipped (symlink creation is not
  permitted for this account). On Linux the symlink tests raise instead of skipping when a symlink
  cannot be created, so a Linux CI run cannot silently skip them. Focused Linux evidence (container,
  `python:3.12-slim`, root; the 3 skips are the Docker smoke, which needs the local image):

  ```sh
  docker run --rm -v "$PWD:/src:ro" python:3.12-slim bash -c 'apt-get update -qq; apt-get install -y -qq git;     cp -r /src /work && cd /work && pip install -q pytest httpx fastapi "psycopg[binary,pool]" uvicorn;     PYTHONPATH=src python -m pytest tests/test_anvil_adapter.py -q -rs'
  # 75 passed, 3 skipped
  ```
* The Docker smoke and live platform run below were done with the first build; the smoke tests
  were re-run on the rebuilt image, the 4-task live run was not repeated (wrapper unchanged).
* Live platform run (own Postgres, API, worker, real Docker, synthetic suite, 1 seed, 4 tasks, run
  `dc6b6c91…`): 4 trials `scored`, `resolved=0`, empty patch, scorer cases `test_f2p` failed and
  `test_p2p` passed, failure tag `tests_failed` (heuristic, uncalibrated), trajectory starts with
  the provenance event, zero spend. Driven with `python -m proving_ground.client_cli`.

## Limits

* Zero measured capability: no benchmark, no model, no calibrated comparison. Do not cite it as one.
* The Anvil version here cannot edit files in mock mode; the replacement path is exercised only by
  a fake Anvil in unit tests. A future Anvil with real edit proposals needs an explicit approval
  story (its checkpoints require interactive approval) before this wrapper can claim patches.
* Anvil's own docs say its secret-filename filter is a heuristic; the wrapper's content-free trace
  and fixed workspace are the real protection, not that filter.
* Anvil has no license file: build and use the image locally only, do not push or share it.
* `anvil_pg_adapter.py` trusts the image it ships in; it does not defend against a hostile
  Anvil package, only against accidental or malformed behaviour. Docker isolation is the boundary.
