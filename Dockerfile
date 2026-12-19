FROM python:3.12-slim
WORKDIR /app

# The bot uses psycopg 3 for PostgreSQL at startup and during migrations.
RUN pip install --no-cache-dir "psycopg[binary]>=3.2,<4"

COPY src ./src
COPY miniapp ./miniapp
ENV PYTHONPATH=/app/src PYTHONUNBUFFERED=1 STATE_PATH=/data/bot.json
CMD ["python", "-m", "group_intelligence.bot"]
