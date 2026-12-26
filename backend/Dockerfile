FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/workspace/backend:/workspace \
    PORT=8000

WORKDIR /workspace

RUN addgroup --system --gid 1001 appgroup \
    && adduser --system --uid 1001 --gid 1001 --home /home/appuser appuser

COPY backend/requirements.txt ./backend/requirements.txt
RUN pip install --upgrade pip && pip install -r backend/requirements.txt

COPY backend ./backend
COPY mcp_server ./mcp_server
COPY agent ./agent
COPY data ./data

RUN sed -i 's/\r$//' /workspace/backend/entrypoint.sh \
    && chmod +x /workspace/backend/entrypoint.sh \
    && chown -R appuser:appgroup /workspace

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os, urllib.request; port = os.getenv('PORT', os.getenv('BACKEND_PORT', '8000')); urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=3)"

CMD ["/workspace/backend/entrypoint.sh"]
