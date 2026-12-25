# syntax=docker/dockerfile:1

# --- Stage 1: Build isolated virtual environment ---
FROM python:3.11-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt ./
# psycopg2-binary ships prebuilt wheels with libpq bundled (no compiler needed).
# Gunicorn serves WSGI in production; remove build-only tooling from the runtime venv
# to shrink attack surface and eliminate vendored setuptools CVEs (jaraco.context, wheel).
RUN pip install --no-cache-dir -r requirements.txt gunicorn==27.0.1 \
    && python -m pip uninstall -y setuptools wheel pip

# --- Stage 2: Slim non-root runtime ---
FROM python:3.11-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DJANGO_SETTINGS_MODULE=config.settings \
    PATH="/opt/venv/bin:$PATH"

# Remove unused build-time setuptools/wheel vendored packages from base image.
RUN rm -rf /usr/local/lib/python3.11/site-packages/setuptools* /usr/local/lib/python3.11/site-packages/wheel*

# Explicit non-root UID/GID with no home directory or login shell.
RUN groupadd --gid 10001 appgroup \
    && useradd --uid 10001 --gid appgroup --no-create-home --shell /usr/sbin/nologin appuser

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv

# Copy only runtime code (no host venv, docs, tests, or sqlite files).
COPY --chown=appuser:appgroup manage.py ./
COPY --chown=appuser:appgroup config ./config
COPY --chown=appuser:appgroup notifications ./notifications

USER 10001:10001

EXPOSE 8000

# Default command runs the REST API.
# For the RabbitMQ consumer worker, reuse this exact image with:
#   command: ["python", "manage.py", "consume_order_events"]
# Health endpoints (for Compose/Kubernetes probes):
#   /health/liveness/  and  /health/readiness/
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "2", "--threads", "2", "--timeout", "60", "--access-logfile", "-", "--error-logfile", "-"]
