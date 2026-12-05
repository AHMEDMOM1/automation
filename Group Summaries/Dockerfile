FROM ghcr.io/tashfeenahmed/freellmapi:latest

USER root

RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    python3-venv \
    python3-pip \
    chromium \
    chromium-driver \
    fonts-noto-core \
    fonts-dejavu-core \
    ca-certificates \
    curl \
    libnss3 \
    libgbm1 \
    libasound2 \
    sqlite3 \
    && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /app/bot /app/bot/selenium-profile /app/bot/.tmp /app/server/data

COPY requirements.txt /app/bot/requirements.txt
RUN python3 -m venv /app/bot/.venv \
    && /app/bot/.venv/bin/pip install --no-cache-dir --upgrade pip \
    && /app/bot/.venv/bin/pip install --no-cache-dir -r /app/bot/requirements.txt

COPY bot.py /app/bot/bot.py
COPY config /app/bot/config
COPY execution /app/bot/execution
COPY orchestration /app/bot/orchestration
COPY entrypoint.sh /app/bot/entrypoint.sh

RUN sed -i 's/\r$//' /app/bot/entrypoint.sh \
    && chmod +x /app/bot/entrypoint.sh \
    && chown -R node:node /app/bot /app/server/data \
    && chmod -R u+rwX,g+rwX /app/bot /app/server/data

ENV NODE_ENV=production \
    PORT=7860 \
    HOST=0.0.0.0 \
    FREELLMAPI_BASE_URL=http://127.0.0.1:7860/v1 \
    FREELLMAPI_MODEL=auto \
    AUTO_SYNC_FREELLMAPI_KEY=true \
    SELENIUM_HEADLESS=true \
    CHROME_BINARY=/usr/bin/chromium \
    CHROMEDRIVER_PATH=/usr/bin/chromedriver \
    SELENIUM_PROFILE_DIR=/app/bot/selenium-profile \
    DIGEST_STATE_STORE=/app/bot/.tmp/state.json \
    REQUIRE_ALLOWED_CHAT_IDS=true \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8

WORKDIR /app/bot
USER node

EXPOSE 7860

ENTRYPOINT []
CMD ["/bin/sh", "/app/bot/entrypoint.sh"]
