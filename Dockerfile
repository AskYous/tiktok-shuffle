FROM python:3.11-slim

# Chromium is what actually talks to TikTok; the service drives it over CDP.
RUN apt-get update && apt-get install -y --no-install-recommends \
      chromium \
      fonts-dejavu-core \
      fonts-noto-core \
      ca-certificates \
      dumb-init \
    && rm -rf /var/lib/apt/lists/*

ENV CHROME_BIN=/usr/bin/chromium \
    CHROME_NO_SANDBOX=1 \
    HEADLESS=1 \
    DATA_DIR=/data \
    PROFILE_DIR=/data/profile \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY tt /app/tt
COPY play.html player.html /app/

EXPOSE 8000

CMD ["dumb-init", "--", "python3", "tt/service.py", "8000"]
