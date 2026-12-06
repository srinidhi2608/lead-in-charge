# syntax=docker/dockerfile:1
# Delivery Governance Engine: multi-stage image.
#   docker compose up --build                       → runtime (default, last stage)
#   docker build --target test -t dga-test . && docker run --rm dga-test   → pytest
# No secrets are copied into any stage (.env is excluded by .dockerignore).
# Behind a TLS-inspecting corporate proxy, let pip trust its CA for the build only
# (BuildKit secret: mounted per RUN, never stored in a layer):
#   docker build --secret id=build_ca,src=/path/to/ca-bundle.pem -t delivery-governance-agent:local .

ARG PYTHON_VERSION=3.12

# ---------------------------------------------------------------------------- base
FROM python:${PYTHON_VERSION}-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt ./
RUN --mount=type=secret,id=build_ca \
    if [ -s /run/secrets/build_ca ]; then export PIP_CERT=/run/secrets/build_ca; fi \
 && pip install --no-cache-dir -r requirements.txt
COPY app ./app
# Default (secret-free) config; docker-compose mounts the real one read-only over it.
COPY config ./config

# ---------------------------------------------------------------------------- test
FROM base AS test
COPY requirements-dev.txt pytest.ini ./
RUN --mount=type=secret,id=build_ca \
    if [ -s /run/secrets/build_ca ]; then export PIP_CERT=/run/secrets/build_ca; fi \
 && pip install --no-cache-dir -r requirements-dev.txt
COPY tests ./tests
CMD ["python", "-m", "pytest", "-q"]

# ---------------------------------------------------------------------------- runtime
FROM base AS runtime
ARG APP_UID=1000
ARG APP_GID=1000
RUN groupadd --gid "${APP_GID}" app \
 && useradd --uid "${APP_UID}" --gid app --home-dir /app --no-create-home --shell /usr/sbin/nologin app \
 && mkdir -p /app/data /app/certs \
 && chown app:app /app/data
# EXTRA_CA_CERTS: corporate root CAs (./certs, mounted read-only) added on top of the public CAs.
ENV CONFIG_PATH=/app/config/lead-config.yaml \
    DB_PATH=/app/data/pulse_history.db \
    EXTRA_CA_CERTS=/app/certs
USER app
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4).status == 200 else 1)"]
# Single worker: APScheduler runs in-process.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--no-server-header"]
