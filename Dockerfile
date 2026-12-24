# The trading bot as one small container: used by docker-compose on your PC and by Koyeb (worker service).
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
# Slow internet: wait up to 2 minutes per download and retry 10 times before giving up
RUN pip install --no-cache-dir --default-timeout=120 --retries 10 -r requirements.txt
COPY src/ src/
ENV PYTHONUNBUFFERED=1 TZ=UTC BOT_DATA_DIR=/app/data
RUN mkdir -p /app/data
# No port: the bot only makes outgoing connections (Alpaca, Telegram), so it runs as a Koyeb "worker".
CMD ["python", "src/daily_bot.py"]
