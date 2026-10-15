# one image for every sandbox service; the compose command selects the module
FROM python:3.11.10-slim

ENV PYTHONUNBUFFERED=1 \
    OMP_NUM_THREADS=1 \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH="/app/.venv/bin:${PATH}" \
    PYTHONPATH=/app:/app/src

COPY --from=ghcr.io/astral-sh/uv:0.13.0 /uv /usr/local/bin/uv

WORKDIR /app

COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --only-group sandbox --no-install-project

COPY configs/ ./configs/
COPY src/incidentpilot/__init__.py ./src/incidentpilot/__init__.py
COPY src/incidentpilot/common/__init__.py src/incidentpilot/common/config.py src/incidentpilot/common/settings.py ./src/incidentpilot/common/
COPY src/incidentpilot/eval/__init__.py src/incidentpilot/eval/manifest.py ./src/incidentpilot/eval/
COPY sandbox/ ./sandbox/

RUN mkdir -p /var/log/sandbox /models /data/training /faults
