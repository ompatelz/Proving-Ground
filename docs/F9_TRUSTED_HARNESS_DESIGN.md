# F9 / decision D4: hostile-scorer boundary — blocker and proposed design (for review)

Status: **design proposal, not implemented.** Today F9 is *partial*: the platform scores in a fresh,
network-less, read-only, uid-65534 container and rejects test/scorer edits and unsafe paths, which
holds for cooperative or merely buggy submissions only.

## Structural blocker (why a generic fix is not available)
The scored command runs *the submission's code under the task's own test framework* in one container
and one process tree (`bound_runner.py score`: apply replacements, restore hidden tests, then run the
scorer command; the case report is a file `$PG_CASES` written by the scorer, or by whatever shares
its process). Arbitrary code under test can therefore (1) write `$PG_CASES` or any file the runner
later reads, (2) monkeypatch the framework in-process (e.g. `unittest.TestResult`, pytest hooks via
`conftest.py` it is allowed to add), (3) kill or replace the reporter, (4) exit 0. Running the scorer as
another UID, dropping capabilities or adding a seccomp profile does not change this: the forged outcome
is produced by code that legitimately runs inside the framework's own process. This is a property of
"execute untrusted tests-plus-code in one interpreter", not a missing flag, so the platform's claim
stays "cooperative submissions only" (README/PLATFORM threat model).

## Proposed design (trusted harness with a split boundary)
1. **Two containers, one-way data flow.** *Execution container* (untrusted): repo copy + submission,
   no network, runs the task test command and may only emit raw evidence (stdout/stderr, a
   framework-native result file such as JUnit XML, exit status) to a bind-free pipe: the worker reads
   it over `docker logs`/stdout framing, never from a shared writable mount.
2. **Trusted verifier outside that container.** A host-side (or separate hardened container) parser
   per framework turns *raw evidence* into `{name,status}` cases. It treats the evidence as hostile
   text: size/line bounded, strict schema, case names must belong to the task's declared F2P/P2P sets
   (the existing `evaluate_cases` strictness), and any unexpected, duplicate or missing required case
   is `unresolved`.
3. **Make forgery detectable, not impossible.** Add a per-trial random nonce known only to the
   verifier and delivered to the execution container solely *after* the submission has been applied and
   frozen, through a pre-existing trusted plugin loaded from a read-only path (a pytest plugin/unittest
   runner wrapper) that signs each case result (HMAC over name, status, nonce). Code that runs inside
   the same interpreter *can still read the nonce*, so this only raises the bar against accidental
   or naive forgery. It does not defeat a determined adversary; state that explicitly.
4. **What actually defeats forgery: re-derive outcomes outside the adversary's reach.** For tasks
   where it is feasible, replay each reported-pass F2P test in a second, fresh container using the
   *hidden gold behaviour check*: run the verifier-owned test files against the submission's
   *behaviour* through a narrow I/O interface (subprocess with serialised inputs/outputs), so the
   submission cannot touch the framework that judges it. This changes task design (tests must call the
   code through a boundary) and is only generic for languages/tasks with a process-level API.
5. **Stronger isolation for the execution container** (not a substitute for 1-4): gVisor/Kata runtime,
   per-attempt seccomp profile, no shared tmpfs with the verifier, and a hard wall/CPU/memory cap with
   the process group killed on timeout (already done).

## Recommendation and decision needed (D4)
- Accept **"cooperative submissions only" for the current release** and keep the wording in the docs
  (done), because items 1-2 are a runner rewrite per framework and 4 requires task redesign.
- If hostile agents must be supported, approve steps 1-2 first (raw-evidence split plus a strict
  trusted parser for the one framework the first real benchmark needs), then 5; treat 3 as hygiene.
- Do not claim hostile-scorer safety from a different UID, dropped capabilities or the read-only
  root: none of them stop in-process forgery.

Open questions for the reviewer: which first benchmark/framework (decides the parser), whether tasks may
be redesigned for item 4, and whether a gVisor runtime is available on the target deployment hosts.
