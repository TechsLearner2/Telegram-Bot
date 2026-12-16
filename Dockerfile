FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# curl for healthchecks/debugging; sqlite3 CLI for backups; ffmpeg for voice/video; libgomp1 for ML (OpenMP)
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl sqlite3 ffmpeg libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade "pip>=26.2" "setuptools>=84.1.0" \
    && pip install --no-cache-dir -r requirements.txt

# Headless Chromium for the browser_* agent tools (open sites, play games, screenshots).
# Runs as root before the unprivileged user switch so --with-deps can apt-install system libs.
RUN python -m playwright install --with-deps chromium

COPY . .

# Non-root user. The code sandbox runs Python subprocesses in /tmp, which this
# user can write to; the SQLite DB lives in the mounted /app/data volume.
RUN useradd --create-home --uid 1000 jarvis \
    && mkdir -p /app/data \
    && chown -R jarvis:jarvis /app
USER jarvis

VOLUME ["/app/data"]

HEALTHCHECK --interval=60s --timeout=10s --start-period=20s --retries=3 \
    CMD python -c "import sqlite3,os; sqlite3.connect(os.environ.get('DATABASE_PATH','data/bot.db')).close()"

CMD ["python", "main.py"]
