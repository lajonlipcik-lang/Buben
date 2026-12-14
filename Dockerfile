FROM python:3.12-slim
WORKDIR /app
COPY src ./src
ENV PYTHONPATH=/app/src PYTHONUNBUFFERED=1 STATE_PATH=/data/bot.json
CMD ["python", "-m", "group_intelligence.bot"]
