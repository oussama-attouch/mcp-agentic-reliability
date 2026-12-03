# Phase 2 + Phase 3 - LangGraph router and control-panel API
#
# The image mirrors the repo layout (/app/router + /app/evaluation) because
# router/api.py imports the sibling `evaluation` package via a repo-root
# sys.path bootstrap.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY router/requirements.txt ./router/requirements.txt
RUN pip install --no-cache-dir -r router/requirements.txt

COPY router/ ./router/
COPY evaluation/ ./evaluation/

WORKDIR /app/router

EXPOSE 8001

HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8001/api/health', timeout=3).status==200 else 1)"

CMD ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8001"]
