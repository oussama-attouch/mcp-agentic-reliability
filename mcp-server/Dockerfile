# Phase 1 - analytics MCP server (read-only DuckDB data plane)
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MCP_HOST=0.0.0.0 \
    MCP_PORT=8000

WORKDIR /app

COPY mcp-server/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY mcp-server/init_db.py mcp-server/schemas.py mcp-server/database.py mcp-server/server.py ./

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).status==200 else 1)"

# Seed the deterministic DuckDB file, then serve. `--no-verify` keeps startup fast.
CMD ["sh", "-c", "python init_db.py --no-verify && exec uvicorn server:app --host 0.0.0.0 --port 8000"]
