FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    FAB_RAG_DATA_DIR=/app/runtime_data \
    FAB_RAG_HOST=0.0.0.0 \
    FAB_RAG_PORT=8000

WORKDIR /app

COPY pyproject.toml requirements.txt ./
COPY src ./src
COPY configs ./configs
COPY sample_data ./sample_data
COPY tests ./tests

RUN mkdir -p /app/runtime_data

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)" || exit 1

CMD ["python3", "-m", "factory_sop_rag", "serve", "--host", "0.0.0.0", "--port", "8000", "--bootstrap-sample"]
