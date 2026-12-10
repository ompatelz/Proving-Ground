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
  accepted; everything else on stdout/stderr is bounded, redacted log text.
- **exit**: 0 on a produced patch (may be empty), nonzero otherwise. Timeouts are enforced by the worker.

Anvil is not required to exist: `agent_runtime/run.py mock` is a conforming reference. No Anvil
integration has been run.

## Image-bound tasks

For tasks bound from an imported suite the bundle's `task.files` are the text files exported from the
pinned image's `/repo` (at most 2000 files / 8 MB), `writable_paths` lists exactly those paths and
`issue` is the plan's `issue_text`. Hints, gold patches and tests are never included. Return
full-file `replacements` as usual; paths must be relative, inside the repo and not under `.git`.
An `anvil` agent registered without `config.command` runs `anvil-pg-adapter`.
