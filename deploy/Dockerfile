FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 PORT=18421 DATA_DIR=/var/lib/board

RUN groupadd --system board && useradd --system --gid board board \
    && mkdir -p /var/lib/board && chown board:board /var/lib/board
COPY server.py sync_server.py sync_engine.py state_store.py scanner.py ai_connect.py updater.py ./
COPY static/ static/
COPY assets/ assets/

USER board
EXPOSE 18421
HEALTHCHECK --interval=30s --timeout=5s --retries=3 CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ['PORT'] + '/healthz', timeout=3).close()"]
CMD ["python", "sync_server.py"]
