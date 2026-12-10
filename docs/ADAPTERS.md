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
