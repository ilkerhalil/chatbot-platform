FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first so the layer cache survives source edits.
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir ".[api]"

COPY platform.yaml ./
COPY assistants ./assistants
COPY knowledge ./knowledge
COPY evals ./evals

RUN useradd --create-home --uid 10001 app && mkdir -p /app/var && chown -R app:app /app
USER app

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/healthz')"

# Ingest at start so a fresh volume is usable; idempotent by design.
CMD ["sh", "-c", "chatbot ingest --config platform.yaml && chatbot serve --config platform.yaml --host 0.0.0.0 --port 8080"]
