FROM python:3.12-slim

ARG GATEWAY_GIT_SHA=unknown
ARG GATEWAY_BUILD_VERSION=unknown
LABEL org.opencontainers.image.revision=${GATEWAY_GIT_SHA} \
      org.opencontainers.image.version=${GATEWAY_BUILD_VERSION}
ENV GATEWAY_GIT_SHA=${GATEWAY_GIT_SHA} \
    GATEWAY_BUILD_VERSION=${GATEWAY_BUILD_VERSION}

WORKDIR /app

# Dependencias del sistema mínimas
RUN apt-get update && apt-get install -y --no-install-recommends curl && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/

EXPOSE 9000

# Sin --proxy-headers de uvicorn: con "--forwarded-allow-ips *" tomaba el primer
# X-Forwarded-For, que elige el cliente. TrustedProxyMiddleware (app/core/client_ip.py)
# toma la IP de CF-Connecting-IP y el esquema de X-Forwarded-Proto sólo si la
# conexión llega desde FORWARDED_ALLOW_IPS (loopback o bridge de Docker, donde
# entra cloudflared/Nginx); si llega directo al puerto, los ignora. Sin el esquema
# los redirects saldrían como http:// (mixed content). El puerto se publica sólo
# en loopback.
ENV FORWARDED_ALLOW_IPS=127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "9000", "--no-proxy-headers"]
