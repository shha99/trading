FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATA_DIR=/app/data TZ=UTC
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bb_trend_breakout.py ./
COPY bbbot ./bbbot
COPY deploy/healthcheck.py ./deploy/healthcheck.py
RUN useradd -m bot && mkdir -p /app/data && chown -R bot /app
USER bot
HEALTHCHECK --interval=10m --timeout=10s --start-period=15m CMD python deploy/healthcheck.py
CMD ["python", "-m", "bbbot", "run"]
