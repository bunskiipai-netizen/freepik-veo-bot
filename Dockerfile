FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY freepik_veo_bot ./freepik_veo_bot

RUN pip install --upgrade pip && pip install .

RUN mkdir -p /app/data
ENV DB_PATH=/app/data/bot.sqlite3

CMD ["python", "-m", "freepik_veo_bot"]
