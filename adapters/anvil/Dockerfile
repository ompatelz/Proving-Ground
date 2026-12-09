# Local-only build of the Anvil adapter image. Use build_image.py: it assembles a temporary
# context holding ONLY Anvil's tracked package files, this wrapper and a provenance file.
# build_image.py passes the resolved local image id; the default is for manual builds only.
ARG BASE_IMAGE=python:3.12-slim
FROM ${BASE_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
COPY anvil-src/ /tmp/anvil-src/
RUN pip install --no-cache-dir /tmp/anvil-src && rm -rf /tmp/anvil-src
COPY anvil_pg_adapter.py /usr/local/bin/anvil-pg-adapter
COPY provenance.json /opt/pg-anvil/provenance.json
RUN chmod 0555 /usr/local/bin/anvil-pg-adapter && chmod 0444 /opt/pg-anvil/provenance.json
# The worker runs this image read-only, as 65534, with no network and no provider key.
USER 65534:65534
