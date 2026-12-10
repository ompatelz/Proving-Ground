# Proving Ground — Gated Roadmap

> **Status 2026-12-10.** Phases 0-2, 4-7 are built and verified on synthetic data; phase 3 (real scorer and importer) is
> built but has run only on a synthetic repo image; phase 8 is partial. The phase 3 exit gate on a **pinned public
> subset** and the phase 4 real-provider budget check are **not met** (no dataset, terms review or paid key here).
> Authoritative status: [RELEASE_AUDIT.md](RELEASE_AUDIT.md).

Planning sequence based on the supplied portfolio brief. The eight-week estimate is illustrative and depends on available study/build time, hardware, benchmark access, and API spend. Each phase should leave a useful artifact; do not advance by calendar alone.

| Phase | Deliverable | Exit gate |
|---|---|---|
| 0. Learn and decide | Explain experiment noise, paired outcomes, task scoring, leases, and sandbox trust boundaries; record local runtime and budget choices. | Owner can teach back the core concepts; proposed stack/scope and resource limits are explicitly chosen. |
| 1. Harness skeleton | Task schema, run/trial identity, API skeleton, mock agent, synthetic suite, local report. | End-to-end mock run succeeds; known-good patch resolves and empty/bad patch fails. |
| 2. Worker reliability | Leased work queue, heartbeat, attempt log, reaper, sandbox runner, artifact capture. | Kill worker mid-trial; retry finishes once and infrastructure failure is not scored as agent failure. |
| 3. Real scorer and task importer | Fresh-container scorer; one pinned public benchmark subset; provenance and terms record. | Gold/negative controls pass; image/task versions and scoring assumptions are reproducible. |
| 4. Adapter and budget proxy | Naive and Anvil adapters; short-lived proxy tokens, request/cost logging, caps, optional cassette mode. | Same run path evaluates mock/naive/Anvil; hard budget cap verified without exposing provider keys. |
| 5. Statistical core | Paired comparison, confidence intervals, MDE/sensitivity display, cost intervals, flake sampling. | Analysis tested on hand-worked fixtures and simulated known null/effect data; weak evidence can be inconclusive. |
| 6. Review interface | Comparison view, flipped-task list, trajectory viewer, cost/quality chart, CSV/JSON export. | Reviewer can go from verdict to task pair, trace and raw result; values reconcile with source artifacts. |
| 7. CI gate | Reusable GitHub Action comparing base and candidate on a small pinned suite. | Reproducible cache key, useful gate reasons, cost delta, uncertainty and inconclusive state; no stale comparison. |
| 8. Release evidence | Docs, reproducibility commands, limitations, demo, verified results and bug log. | Clean local setup reproduces a small run and report; every public claim points to evidence. |

## Stop and revise conditions

Pause the next gate if scorer controls fail, task terms/provenance are unclear, sandbox boundaries cannot be enforced, infrastructure failures are counted as agent failures, paired inputs differ, results cannot be recomputed, the MDE is too large for the intended claim, API spending is not capped, or dashboard work is displacing measurement validity.

## Integration gates

- Integrate Anvil only after both projects have stable adapter and trace contracts; keep mock and naive adapters for harness validation.
- Integrate Loom only after Proving Ground can run and report a durable evaluation job independently. Integration must not be required to reproduce standalone results.
- Treat integration demonstrations as separate evidence from standalone correctness, statistics, and performance results.
