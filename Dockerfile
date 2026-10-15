FROM python:3.11.10-slim

ENV OMP_NUM_THREADS=1 \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_COMPILE_BYTECODE=1 \
    PATH="/app/.venv/bin:${PATH}"

COPY --from=ghcr.io/astral-sh/uv:0.13.0 /uv /usr/local/bin/uv

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project

RUN python -c "from fastembed import TextEmbedding; TextEmbedding('BAAI/bge-small-en-v1.5')"

COPY README.md LICENSE ./
COPY src/ ./src/
COPY scripts/ ./scripts/
COPY runbooks/ ./runbooks/
COPY configs/ ./configs/
RUN uv sync --frozen --no-dev

RUN mkdir -p /app/logs /app/data

CMD ["uvicorn", "incidentpilot.api.webhook:app", "--host", "0.0.0.0", "--port", "8000"]
