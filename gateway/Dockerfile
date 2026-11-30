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

# --proxy-headers: uvicorn toma X-Forwarded-Proto/For sólo de los proxies de
# FORWARDED_ALLOW_IPS (loopback y redes privadas: cloudflared, Nginx o el bridge
# de Docker). Sin esto los redirects salen como http:// (mixed content). Nunca
# "*": con "*" uvicorn toma el primer X-Forwarded-For, que elige el cliente. La
# clave del rate limit es CF-Connecting-IP (app/core/client_ip.py). Sólo es
# seguro con el puerto publicado en loopback.
ENV FORWARDED_ALLOW_IPS=127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "9000", "--proxy-headers"]
