FROM python:3.12-slim

# ffmpeg compresses videos that are over the upload limit
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py db.py media.py season.py folders.py season_index.py ./
COPY assets ./assets

# Runs as an ordinary user (uid 1000). Everything that must survive a rebuild lives in /data.
RUN useradd --uid 1000 --create-home bot && mkdir -p /data && chown bot:bot /data
USER bot

ENV PYTHONUNBUFFERED=1 \
    DB_PATH=/data/meta.db \
    TEMP_DIR=/data/tmp

CMD ["python", "bot.py"]
