# Build from the repository root:  docker build -f examples/pytest-bound/Dockerfile -t pg-pytest-bound:1 .
# Synthetic example image. pytest is installed at build time (network needed once); scoring itself runs
# with no network. The scorer lives under /opt, outside the repository the agent can edit.
FROM python:3.12-slim
ARG BASE_COMMIT=cccccccccccccccccccccccccccccccccccccccc
LABEL pg.base_commit=$BASE_COMMIT
RUN pip install --no-cache-dir pytest==8.4.2
COPY examples/pytest-bound/repo /repo
COPY scorers/pg_pytest_score.py /opt/pg_pytest_score.py
