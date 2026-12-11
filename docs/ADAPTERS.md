# Agent adapter contract (mock, naive, Anvil)

An agent is run as one container per attempt: image from the registration, command from the adapter
(`mock`/`naive`: the in-repo script `agent_runtime/run.py`; `anvil`: `config.command`, default
`["anvil-pg-adapter"]` in the registered image).

- **stdin**: one JSON bundle `{task:{task_id,issue,files,writable_paths}, seed, attempt_no, config}`.
  The scorer and tests are never included.
- **env**: `PG_PROXY_URL`, `PG_PROXY_TOKEN` (trial-scoped, short-lived), `PG_AGENT_MARKER`,
  `PG_ATTEMPT_NO`. No provider key exists. Model calls: `POST $PG_PROXY_URL/v1/chat/completions`
  (OpenAI-compatible, `max_tokens` required, 402 = budget exhausted).
- **stdout**: exactly one line = `PG_AGENT_MARKER` value verbatim + JSON
  `{"replacements":[[path,content],...],"trace":[{"kind","summary"}]}`. Only writable paths are
  accepted; everything else on stdout/stderr is bounded, redacted log text. A unified-diff form is
  also accepted: see *Submission formats* below.
- **exit**: 0 on a produced patch (may be empty), nonzero otherwise. Timeouts are enforced by the worker.

## Submission formats

An agent returns exactly one of these (never both, no other keys besides `trace`):

1. **Full-file replacements** (unchanged): `{"replacements": [[path, content], ...], "trace": [...]}`.
2. **Unified diff** (`pg-unified-diff/1`):
   `{"patch": {"format": "pg-unified-diff/1", "diff": "<unified diff text>"}, "trace": [...]}`.
   The platform (not the agent, and no `patch`/`git` process) applies it in pure Python to the exact
   baseline the agent was shown: for synthetic tasks the task files, for bound tasks the exported
   repository files. Application is exact: hunk line numbers, counts, context and removed lines must
   match at the stated position, with no offset search or fuzz, and `\ No newline at end of file`
   markers must agree with the baseline. Anything else is a deterministic `agent_error`
   ("invalid submission: ..."), never a platform fault, and the raw diff is kept as the
   `submission_diff` artifact next to the applied `patch` artifact.

Accepted grammar: optional `diff --git a/P b/P`, `index ...` and `new file mode 100644` /
`deleted file mode 100644` headers, then `--- a/P` + `+++ b/P` (modify), `--- /dev/null` + `+++ b/P`
(add, one `@@ -0,0 +1,N @@` hunk) or `--- a/P` + `+++ /dev/null` (delete, every line removed). The `a/`
and `b/` prefixes are required, the text must be UTF-8 and end with a newline.
Rejected: renames and copies, mode changes, symlinks, binary patches and NUL bytes, adding or deleting
an empty file, a path that is empty, absolute, drive/Windows-style (`\`, `:`), contains `.`/`..`
segments or a `.git` component, duplicate or case-insensitively conflicting targets, a modify or
delete of a file that was not exported (binary, oversized, symlink, skipped), an add over an existing
path (or one that needs an existing file as a directory), and any edit of a *protected* path (the
hidden `test_files` keys and `test_patch` targets of a bound task).
Limits (fixed, not widened for diffs): diff <= 400,000 bytes, <= 20 files, <= 200 hunks, each resulting
file <= 256,000 bytes and all results <= 900,000 bytes. Synthetic tasks accept modifications of their
declared writable files only. For bound tasks the scorer is also told which paths were added (they
must not exist in the image repository, nor have a non-directory parent) and which were deleted
(must be regular files); the hidden tests are restored as before.
Retention and secrets: the *applied and scored* content is always the agent's original submission, but
the retained `patch` and `submission_diff` artifacts, trace events, error text and score detail are
redacted evidence: the attempt's own proxy credential and the usual secret patterns become
`[REDACTED]` (trace values are redacted before they are truncated). Only `kind`, `summary` and
`tokens` of a trace event are kept; other fields such as reasoning or thoughts are dropped, but free
text in `summary` cannot be proven reasoning-free. Each result's provenance has `submission_evidence`:
`execution_sha256` hashes the exact content that was applied (replacements as canonical JSON, or the
diff text), `redacted`/`artifact_content` say whether the stored artifacts differ from it, and the
`sha256` in the artifacts table describes the stored (redacted) evidence.
`redacted` is true if any retained representation (`patch`, `submission_diff`) was redacted; `artifacts.<name>`
has per-artifact `redacted`/`transcoded`/`truncated` flags. A diff that is not valid UTF-8 (e.g. a lone
surrogate) is an `agent_error`; its stored evidence is backslash-escaped and capped.
The in-repo `mock` adapter returns a diff for tasks listed in `config.diffs` ({task_id: diff text}).

Anvil is not required to exist: `agent_runtime/run.py mock` is a conforming reference. No Anvil
integration has been run.

## Image-bound tasks

For tasks bound from an imported suite the bundle's `task.files` are the text files exported from the
pinned image's `/repo` (at most 2000 files / 8 MB), `writable_paths` lists exactly those paths and
`issue` is the plan's `issue_text`. Hints, gold patches and tests are never included. Return
full-file `replacements` as usual; paths must be relative, inside the repo and not under `.git`.
An `anvil` agent registered without `config.command` runs `anvil-pg-adapter`.

# Scorer adapter: pytest (`scorers/pg_pytest_score.py`)

An image-bound task's scoring command must write a JSON list of `{name, status}` to `$PG_CASES`
(`docs/PLATFORM.md`). `scorers/pg_pytest_score.py` does that for a real Python test runner, pytest, so
an owner does not have to scrape console output. Status: **implemented and run in Docker on a locally
authored synthetic repository** (`examples/pytest-bound/`). It is a harness capability, not a public
benchmark result: no public dataset, image or agent capability is claimed.

**How it works.** The file is both halves of the adapter. As a script it is a small trusted supervisor:
it runs pytest in its own process group with the same file loaded (from its own path) as a pytest plugin, waits
with a deadline, validates what the plugin recorded and only then writes `$PG_CASES` (temporary file +
`os.replace`, so a half-written report is never read). The plugin records one result per **pytest node
id** from pytest's structured `pytest_runtest_logreport` / `pytest_collectreport` hooks, never from
console text. Case names are node ids relative to `$PG_REPO`, for example `tests/test_calc.py::test_add`,
`tests/test_util.py::test_clamp[5-5]` and `tests/test_util.py::TestScale::test_double`; use exactly those
strings as the plan's F2P/P2P names.

| pytest outcome | case status |
|---|---|
| setup, call and teardown passed | `passed` |
| the test body failed | `failed` |
| setup or teardown error, an unfinished test, or a duplicate node id | `error` |
| skip, xfail and xpass | `skipped` (none of them is a pass) |

Required cases that never ran (not collected, deselected, a file that failed to import) are simply
**absent** from the report, so the platform reports them as `missing` and the trial is never resolved.

**Exit status.** `0` means "a trustworthy report was written", even when tests failed; the verdict
(every F2P and P2P case present and `passed`) stays with `binding.evaluate_cases`. Exit `3` means the
report cannot be trusted and the trial cannot resolve, and **no `PG_CASES` file is written**: pytest
killed by a signal, timed out, crashed or exited with a code other than 0/1 (for example 2
interrupted, 5 nothing collected), collection errors, no tests collected, a missing, oversized (over
8 MB), malformed, duplicate-key, too-deep or wrongly typed plugin report, an unknown status, a plugin
exit status that differs from the real process exit code, duplicate node ids, or cases that had to be
dropped. The count and size limits are the bound runner's own (20 000 cases, 4 000 000 encoded bytes
of `PG_CASES`, ids of at most 1000 characters) and are applied three times: while the plugin collects
(never keeping more than fits, and counting what it dropped), when the supervisor reads the report
(size cap before any JSON parsing, then a strict schema check), and on the final bytes. Exit `2` is a
usage error (unknown option; `--timeout` must be a plain number of seconds above 0 and at most 3600,
so `true`, `nan`, `inf`, `1e3`, negative or missing values are refused before pytest starts). The
output echoed to the runner is bounded (3 KB of pytest's tail plus the reasons plus a one-line count
summary); pytest's full output is never stored.

**Using it.** Install pytest in the task image, copy the file *outside* the repository, and use it as
the scoring command:

```
FROM python:3.12-slim
RUN pip install --no-cache-dir pytest==8.4.2          # build time only; scoring runs with no network
COPY repo /repo
COPY pg_pytest_score.py /opt/pg_pytest_score.py
# scoring.command: python /opt/pg_pytest_score.py --timeout 120 -- tests
```

Options: `--timeout SECONDS` (default 600; keep it below the plan's own scorer timeout), `--noconftest`,
`--plugins` (re-enable installed third-party pytest plugins such as pytest-asyncio; they are off by
default so they cannot reshape the report; `PYTEST_ADDOPTS` and `PYTEST_PLUGINS` are always dropped),
and `-- PYTEST_ARGS` (default `.`). The run uses an empty scorer-owned config, so repository
`pytest.ini`/`addopts` (which a submission may overwrite) cannot select or deselect tests, and the
reporter is loaded from the scorer file's path, so a repository file of the same name cannot stand in
for it. The repository root is put first on `sys.path` after the trusted imports (Python 3.11+ keeps
it off `sys.path` until then); a `src` layout needs a setup step or a path argument chosen by the owner.

**Process cleanup.** Pytest and everything it started are removed however the run ends (normal exit,
timeout, exception, SIGTERM/Ctrl-C). On POSIX (the bound runner is Linux) pytest leads its own process
group and one `killpg` removes all descendants, including background children a test left behind. On
Windows (development) pytest is created suspended, put into a Job Object and then resumed, so the job
owns pytest and every process it starts, orphans included; terminating the job removes exactly that
set, `KILL_ON_JOB_CLOSE` does the same if the supervisor itself dies, and if the job cannot be set up the
run fails closed (exit 3). Nothing is found or killed by process name. Tests cover a leftover child after
a normal exit and after a timeout on both OSes, and after SIGTERM (POSIX) or Ctrl-Break (Windows).
Supported platforms for scoring are Linux (the Docker image) and native Windows for development; the CI
`quality (windows-latest)` job runs these host tests.

**Supported runtimes.** Python 3.11 or newer (the scorer exits 2 otherwise) and pytest 8.4.x (the version CI and the example image pin); other pytest versions are not claimed. Linux is the scoring platform; native Windows is supported for development.

**Import isolation.** The launcher drops the repository (the working directory) from `sys.path` on every
Python version before importing anything trusted, loads the reporter from the scorer file's own path and
only then puts the repository first, so a repository `json.py`, `pytest.py` or `importlib.py` cannot
shadow the supervisor's or pytest's imports (tested). Third-party pytest plugins are not autoloaded
unless `--plugins` is given (smoke-tested with one synthetic `pytest11` entry point only; no real third-party plugin such as pytest-asyncio has been verified); `PYTEST_ADDOPTS` and
`PYTEST_PLUGINS` are always dropped. The code under test can still tamper with its own pytest process:
this is not hostile-code-proof scoring.

**Trust model (unchanged).** The code under test runs inside the pytest process, so a hostile
repository can tamper with the framework or the plugin (for example through a `conftest.py` hook that
rewrites outcomes; a test in `tests/test_pytest_scorer.py` documents this). The adapter protects against
accidents and cooperative agents: the scorer is outside the repo, hidden tests are restored by the
runner, it cross-checks the report against pytest's exit code, and it never invents a pass. If a
submission may write files pytest imports (`conftest.py`, plugins), pin them through the task's
`test_files` or run with `--noconftest`. It is **not** hostile-code-proof scoring.

**Worked example.** `examples/pytest-bound/` holds a locally authored repository (`repo/`), hidden
tests (`hidden/test_calc.py`), a gold patch, a `Dockerfile` and `make_suite.py`, which prints the
`pg-custom-suite/1` document for a given image. `tests/test_pytest_scorer_docker.py` builds the image and
drives it through the normal path (full-file replacements and real `pg-unified-diff/1` diffs): gold control 8/8 required cases passed (plus one reported `skipped`),
empty control with exactly the two F2P cases `failed`, a correct fix resolved, a tamper that
overwrites the hidden test restored and failed, an agent that shrinks the visible P2P tests left with
the other cases reported `missing`, and a syntax error giving scorer exit 3 and no resolution. The same task through unified diffs: a diff that modifies `calc.py` and adds a file resolves, a diff touching the hidden test path is an `agent_error`, and a diff that fixes `calc.py` but deletes `util.py` leaves scorer exit 3 (collection error) and nothing resolved.

**Supplying public data later (owner action, not done here).** An owner who has reviewed a public
dataset's terms would: import it with a recorded `TermsReview` (`docs/IMPORTERS.md`); build one image per
repository/commit that contains the repo at the base commit, the repo's test dependencies, pytest and
this scorer, pinned by digest and labelled `pg.base_commit`; make the dataset's F2P/P2P identifiers equal
pytest node ids as this scorer emits them (or write a mapping when they differ, or a different adapter
for repositories that do not use pytest); and then pass gold/empty controls on every image before any
agent run. None of those inputs exist here.
