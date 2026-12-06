# Development workflow

Use Python 3.12 and `uv sync --locked`. Run Ruff lint/format, strict mypy, and pytest before review. Real Docker controls are separate opt-in integration checks; unit mocks do not establish container correctness. The supplied CI workflow runs both categories when a GitHub repo is configured.

Use a short-lived branch for each coherent slice and a pull request explaining behavior, checks, limitations and risks. Require passing checks and review before merge; prefer squash merges for a coherent feature history. Do not merge a failing or unreviewed change. Never commit `.env`, run artifacts, raw provider credentials, environments, or caches. The project repository is `ompatelz/Proving-Ground`.

Change requirements and status alongside intentional contract changes. Add regression tests for meaningful failures. Preserve synthetic controls and immutable recorded evidence. Keep real-agent quality, statistical-method validation, sandbox guarantees and queue recovery as separate evidence categories.
