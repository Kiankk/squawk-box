# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    SQUAWK_HOST=0.0.0.0 \
    SQUAWK_PORT=8000 \
    SQUAWK_DB_PATH=/data/trading.db

# Unprivileged user; /data holds the SQLite database (mount a volume there).
RUN useradd --system --uid 10001 --create-home --shell /usr/sbin/nologin squawk \
    && mkdir -p /app /data \
    && chown squawk:squawk /app /data

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY --chown=squawk:squawk . .
RUN mkdir -p static/audio && chown -R squawk:squawk static/audio

USER squawk
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=6s --start-period=40s --retries=3 \
    CMD ["python", "-m", "squawkbox", "healthcheck"]

CMD ["python", "-m", "squawkbox", "run"]
