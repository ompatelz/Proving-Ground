# Suite importers (`pg-importers/1`)

Package `proving_ground.importers` (stdlib only; no dependency, store, API or CLI changes).
Status: **implemented and unit tested against synthetic fixtures only.** No real SWE-bench data was
downloaded, committed or scored; no benchmark result exists. The importers read **local bytes**:
they never fetch, clone, check out, apply patches, run setup steps or run tests.

## Public API (all pure; inputs and outputs are JSON-serialisable)

| Function | Purpose |
|---|---|
| `import_swebench(path_or_bytes, *, suite_id, suite_version, source, limits, selection=None, fmt=None, on_invalid="error", allow_unreviewed_terms=False, extra_fields=(), read_limits=None)` | Pinned local SWE-bench `.json` (array) / `.jsonl` -> `pg-suite/1` dict |
| `import_custom_suite(path_or_bytes, *, suite_id, suite_version, source, limits, selection=None, on_invalid="error", allow_unreviewed_terms=False, read_limits=None)` | `pg-custom-suite/1` JSON -> `pg-suite/1` dict |
| `verify_suite(suite)` / `dump_suite(suite)` / `load_suite(path_or_bytes)` | Validate the full normalized structure **and** recompute both hashes; raise `ImportError_` (only) on any failure. Store `suite_hash` as the suite identity (F1) |
| `agent_view(task)` | The only fields an agent may see: `task_id`, `repo`, `base_commit`, `issue_text` |
| `seeded_pick(ids, n, seed)`, `decode_tests_field(value)` | Selection and test-list decoding primitives |
| `SourceInfo`, `TermsReview`, `TaskLimits`, `SelectionSpec`, `ReadLimits` | Frozen, validated input contracts |

Errors are `ImportError_` (a `ValueError`); render them as a failed import, never a partial suite.

## Input contracts

* `SourceInfo`: `name`, `revision` (an immutable ref such as a dataset commit SHA or tag; moving refs
  `main/master/head/latest` are rejected), `acquired_on` (`YYYY-MM-DD`), `terms_review`, optional
  `uri` (informational, never fetched), `split`, `license`, `expected_sha256` (a pin: the import
  fails if the measured bytes differ).
* `TermsReview(status, note, reviewer, reviewed_on)`: status `reviewed_permitted`,
  `reviewed_restricted` or `unreviewed`. Reviewed statuses require reviewer and date. **`unreviewed`
  is refused unless `allow_unreviewed_terms=True`** and is still recorded in provenance (F3/F4). The
  importer records a human review; it never decides one.
* `TaskLimits(timeout_s, cpu_count, memory_mb, pids, max_cost_usd, max_tokens)`: required and
  validated (positive, finite, ints except cost). The importer invents no resource numbers (F2).
* `SelectionSpec(seed, sample_size, include_ids, exclusions)`: optional explicit allow-list,
  explicit exclusions (`id -> rationale`, unknown ids are an error), then a seeded sample.
* `ReadLimits`: defaults 128 MiB input, 100 000 records, 8 MiB per JSONL line.

## Output `pg-suite/1`

```
schema, importer_version, kind ("swebench"|"custom"), suite_id, suite_version,
provenance.source: {name, revision, acquired_on, uri, split, license, expected_sha256,
                    terms_review{status,note,reviewer,reviewed_on}, sha256, bytes, record_count}
provenance.selection: {method, seed, sample_size, include_ids, included_ids[],
                       excluded[{task_id, reason, detail}]}
provenance.ignored_fields, provenance.schema_fields / input_schema
tasks[] (sorted by task_id), tasks_hash, suite_hash
```
`excluded.reason` is one of `invalid_record` (only with `on_invalid="exclude"`),
`not_in_include_list`, `explicit_exclusion`, `not_selected_by_seeded_sample`. Every source id is in
exactly one of `included_ids` / `excluded`.

`tasks_hash` = SHA-256 of the canonical JSON (sorted keys, compact, no NaN) of `tasks`;
`suite_hash` = the same over everything except the two hash fields, so it also covers the source
file SHA-256, revision, acquisition date, terms review, selection and seed. The same tasks from
different bytes (e.g. JSON vs JSONL) share `tasks_hash` but not `suite_hash`.

Task `pg-suite-task/1`:

```
task_id, source_kind, repo, base_commit (40-hex), issue_text, hints_text, created_at,
environment {setup_commit, version, image, setup_steps[], image_status},
scoring {kind: "fail_to_pass_pass_to_pass", fail_to_pass[], pass_to_pass[],
         source_representation{FAIL_TO_PASS,PASS_TO_PASS: "json_string"|"list"},
         test_patch, test_files{}, command, trust},
controls {gold_patch}, limits {...}, tags[], extra{}
```

## Dataset input vs trusted executable scorer

* SWE-bench rows supply `test_patch` and the F2P/P2P test ids, which are **unverified dataset
  input** (`scoring.trust = "dataset_input_unverified_not_a_scorer"`, `command = null`,
  `environment.image = null`, `image_status = "unresolved_harness_must_pin_digest"`). A trusted
  harness must bind a pinned image digest and a versioned scoring command before any score is
  accepted; the importer does not define "resolved" (F14), it preserves the inputs for it.
* Custom suites supply a scoring `command`, `setup_steps` and `test_files`
  (`trust = "author_supplied_unexecuted"`). They are validated and stored, never run. The image
  must be pinned by digest (`name@sha256:<64 hex>`).
* `controls.gold_patch` exists for F5 known-good controls and must never reach an agent; use
  `agent_view`.

## SWE-bench source verification

Schema and field representation were checked against primary sources:

* Dataset card, `princeton-nlp/SWE-bench_Lite`
  (<https://huggingface.co/datasets/princeton-nlp/SWE-bench_Lite>, README): 12 string features
  `repo, instance_id, base_commit, patch, test_patch, problem_statement, hints_text, created_at,
  version, FAIL_TO_PASS, PASS_TO_PASS, environment_setup_commit`; splits `dev` (23) and `test`
  (300); `FAIL_TO_PASS`/`PASS_TO_PASS` are typed `str` and described as "a json list of strings".
* Upstream code, `swebench/types.py` (`SWEbenchInstance`, same 12 fields, both test fields `str`)
  and `swebench/harness/utils.py` (`json.loads(f2p) if isinstance(f2p, str) else f2p`) at
  <https://github.com/SWE-bench/SWE-bench>: published data holds JSON-encoded strings while locally
  re-exported data may hold lists. **The importer accepts both** and records which it saw in
  `scoring.source_representation`; a string that decodes to a non-list, non-string entries, empty
  or duplicate entries, an empty `FAIL_TO_PASS`, or F2P/P2P overlap are rejected.
* Both sources were read on 2026-12-09. The paper (Jimenez et al., "SWE-bench: Can Language
  Models Resolve Real-World GitHub Issues?", ICLR 2024) is the benchmark reference.

Strictness: exactly those 12 fields are required and unknown fields are rejected unless named in
`extra_fields` (e.g. `("difficulty",)` for variants that add it); extras must be scalars and are
kept under `task.extra`. `instance_id` must be a safe identifier, `repo` `owner/name`, both commits
40 lowercase hex, `created_at` ISO-8601, patches git unified diffs whose every named path
(`diff --git`, `---`/`+++`, rename/copy lines) passes the repository path-safety check (no
absolute, `..`, backslash, colon or `.` segments). Sizes are bounded; NUL, lone surrogates,
duplicate JSON keys, `NaN`/`Infinity` and hostile nesting are rejected; duplicate `instance_id`s
always fail.

## Terms and licensing status (needs a human decision)

* The SWE-bench code repository is MIT licensed (copyright Jimenez et al., `LICENSE` read
  2026-12-09). The Hugging Face dataset card for SWE-bench_Lite declares **no licence field**, and
  each record contains text/patches from third-party repositories with their own licences. The
  dataset terms are therefore **not reviewed here**: the owner must review them before using
  `reviewed_permitted`. Until then the importer demands `allow_unreviewed_terms=True`.
* **No live sample was downloaded or validated**, and no third-party raw data is committed;
  fixtures in `tests/` are tiny synthetic rows (repository `example/synthetic-lib`). To import real
  data: download it yourself at a pinned revision, record the revision and your terms review in
  `SourceInfo`, and set `expected_sha256` so the bytes are pinned.

## Verification, and what it does not prove

`verify_suite` / `load_suite` / `dump_suite` do two independent things, structure first:

1. **Structural validation** of the whole `pg-suite/1` dict, not relying on any hash: exact field
   sets at every level (suite, provenance, source, terms review, selection, exclusions, task,
   environment, scoring, controls, limits); types (bool is not an int; non-finite numbers
   rejected); `schema`/`importer_version`/`kind`; safe task ids, `owner/name` repos, 40-hex
   commits; text bounds, NUL/surrogate rejection; test lists non-empty/unique/disjoint; every path
   in patches and custom `test_files` safe; custom image digest pinning; kind-specific rules
   (e.g. SWE-bench has no scoring command/image, custom has no `test_patch`); `limits` validated as
   `TaskLimits`; undeclared `extra` keys rejected; counts and selection consistency (sorted unique
   `included_ids` equal to the task ids, unique sorted exclusions disjoint from inclusions,
   `included + excluded == source.record_count`, `method` vs `sample_size`, include-list and
   exclusion-reason consistency, bounded sizes). Wrong types or non-mapping input produce
   `ImportError_`, never `TypeError`/`KeyError`. The importers run the same check on their own
   output.
2. **Hash recomputation** of `tasks_hash` and `suite_hash`.

**Hashes are unkeyed, so they prove internal consistency, not authenticity or origin**: anyone can
edit a suite and recompute both. A malformed suite with correct hashes is rejected by (1); a
well-formed but edited suite with recomputed hashes *passes* (tested). Authenticity therefore
comes only from the store comparing `suite_hash` with the value it recorded from a trusted import
(or a signature added at that layer); never accept a loaded suite on hash validity alone.
`agent_view` still exposes only `task_id`, `repo`, `base_commit` and `issue_text`.

## Determinism and immutability

Selection ranks ids by `SHA-256("{seed}:{id}")` and keeps the first `sample_size`, so it does not
depend on input order, platform or Python's `random` implementation (pinned in a test). Imports
are pure: repeated runs give equal, independent dicts. Any edit after import - task text, test
lists, patches, limits, source hash/revision/date, terms status, selection, seed, version, task
order - fails `verify_suite`/`load_suite`. F1 (immutability once a scored run starts) is enforced
by the store/API layer using `suite_hash`; the importer only supplies the identity.

## Not implemented / gaps

* No downloader, no network access, no git operations, and no live-source validation (by design).
* No conversion to the executable `contracts.Task` or image/scorer binding; a harness must do
  that, including SWE-bench environment image resolution and the official evaluation harness.
* SWE-bench Multimodal/Multilingual or other variants with extra fields are only supported via
  `extra_fields`; their semantics (e.g. image assets) are not modelled.
* F2 fields not in the dataset (image digest for SWE-bench, scoring command) stay `null` until
  bound; limits are caller-supplied, not benchmark-derived.
* Terms review is a recorded human decision, not an automated licence check.
