# syntax=docker/dockerfile:1
# Multi-arch image (linux/amd64, linux/arm64) for the standalone JD SMS login web service.
FROM node:22-bookworm-slim

LABEL org.opencontainers.image.title="jd-sms-login" \
      org.opencontainers.image.description="Pure-protocol JD WeChat mini-program SMS login web service (pt_key / pt_pin)" \
      org.opencontainers.image.licenses="MIT"

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    JDLOGIN_HOST=0.0.0.0 \
    JDLOGIN_PORT=18992 \
    JDLOGIN_DATA_DIR=/data \
    JDCRYPTO_JS=/app/lib/jdCrypto.js

# Debian 12 (bookworm) ships Python 3.11; Node 22 is already in the base image.
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-venv ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Python runtime deps (all binary wheels on amd64 & arm64, no compiler needed)
COPY docker/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt

# Node deps required by jdCrypto.js / jdCommon.js (pure JS, zero native addons)
WORKDIR /app
COPY docker/package.json docker/package-lock.json /app/
RUN npm ci --omit=dev --no-audit --no-fund \
    && npm cache clean --force

# Pinned open-source jdCrypto.js + jdCommon.js (sha256 verified for reproducible builds)
ARG FAKER4_COMMIT=c3b9633cd1df5a73ed40f28cc155335a64e1be0c
RUN mkdir -p /app/lib \
    && curl -fsSL --retry 3 "https://raw.githubusercontent.com/shufflewzc/faker4/${FAKER4_COMMIT}/function/jdCrypto.js" -o /app/lib/jdCrypto.js \
    && curl -fsSL --retry 3 "https://raw.githubusercontent.com/shufflewzc/faker4/${FAKER4_COMMIT}/function/jdCommon.js" -o /app/lib/jdCommon.js \
    && echo "7b0c0134bda8006f49be71af8452f72ba1e255cea5821e212260ec2267c2288d  /app/lib/jdCrypto.js" | sha256sum -c - \
    && echo "35d4c6dc465eed17c3844d77606216238df082b7e4834e946e81efd16f36216d  /app/lib/jdCommon.js" | sha256sum -c -

# Application scripts (code lives in /app, mutable state lives in /data)
COPY scripts/jdlogin_server.py \
     scripts/jd_sms_client.py \
     scripts/jcap_crypto.py \
     scripts/icon_detect.py \
     scripts/h5st_node.js \
     /app/

RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 18992

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD /opt/venv/bin/python3 -c "import urllib.request; op=urllib.request.build_opener(urllib.request.ProxyHandler({})); op.open('http://127.0.0.1:18992/api/ping', timeout=4).read()" || exit 1

CMD ["python3", "/app/jdlogin_server.py"]
