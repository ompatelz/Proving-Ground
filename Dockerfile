# One image for the API, the budget proxy and migrations. The worker is not containerized here:
# it needs the Docker engine to start sandboxes (see docs/PLATFORM.md).
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir . && useradd --uid 10001 --no-create-home pg
USER 10001
EXPOSE 8000
CMD ["proving-ground", "serve", "--host", "0.0.0.0"]
