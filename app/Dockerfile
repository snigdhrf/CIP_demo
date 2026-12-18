# Rinsewise (multi-tenant): one server for every tenant, data in PostgreSQL (schema per tenant), uploads in /files.
# The demo tenant's CIP logs are NOT part of the image: docker-compose mounts ./demo-data read-only at /seed-data.
FROM python:3.12.16-slim-trixie AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

WORKDIR /app

# Dependencies first so code changes do not invalidate this layer.
COPY requirements.txt .
# The libraries' own test suites are dropped (~30 MB; never imported at runtime).
RUN pip install -r requirements.txt \
 && find /usr/local/lib/python3.12/site-packages -depth -type d -name tests -path '*/pandas/*' -exec rm -rf {} + \
 && find /usr/local/lib/python3.12/site-packages -depth -type d -name tests -path '*/numpy/*' -exec rm -rf {} + \
 && groupadd --system --gid 10001 cip \
 && useradd --uid 10001 --gid cip --no-create-home --shell /usr/sbin/nologin cip \
 && mkdir /files && chown cip:cip /files

# Application code stays root-owned and read-only for the runtime user.
COPY cip_alerting/ cip_alerting/
COPY scripts/ scripts/
# web/static: fonts and the default Encytics logos. seed/: the Rinsewise demo logos and the empty reference
# workbook. Both ship in the image so branding never goes missing, even with an empty file store.
COPY web/ web/
COPY seed/ seed/
# Proposed T/A/C rule definitions (to be confirmed by the plant process team; CIP_PROPOSED_RULES=off|show|alert)
COPY rules/ rules/

# Defaults; docker-compose sets the rest. Secrets (JWT_SECRET, passwords, SMTP, Teams) come from .env at run time.
ENV FILES_ROOT=/files \
    CIP_SPEED=60 \
    CIP_START= \
    CIP_PROPOSED_RULES=show \
    CIP_STALE_AFTER_SECONDS=180 \
    PORT=8000

# ---------------------------------------------------------------- tests: docker compose --profile test run --rm tests
FROM base AS test
COPY requirements-dev.txt .
RUN pip install -r requirements-dev.txt
COPY tests/ tests/
USER cip
CMD ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"]

# ---------------------------------------------------------------- runtime (the default target)
FROM base AS runtime
USER cip
EXPOSE 8000
# start-period covers waiting for PostgreSQL and loading the demo workbooks.
HEALTHCHECK --interval=15s --timeout=5s --start-period=90s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"]
CMD ["python", "scripts/platform_server.py"]
