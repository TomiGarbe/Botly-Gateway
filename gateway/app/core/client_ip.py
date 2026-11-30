"""IP real del cliente detrás de Cloudflare.

El Gateway sólo publica su puerto en loopback (producción y celdas): el tráfico
público entra por el túnel de Cloudflare, que fija ``CF-Connecting-IP`` con la IP
que vio y pisa cualquier valor que mande el cliente. ``X-Forwarded-For`` no sirve
como clave: Cloudflare conserva lo que manda el cliente y agrega la IP real al
final, así que confiar en todo el encabezado deja que un cliente elija su IP para
el rate limit.

Sin ``CF-Connecting-IP`` válido (llamadas internas del Core, desarrollo local) se
usa la IP de la conexión que resolvió uvicorn con ``FORWARDED_ALLOW_IPS``.
"""

from __future__ import annotations

import ipaddress

from starlette.requests import Request

CF_CONNECTING_IP_HEADER = "cf-connecting-ip"


def client_ip(request: Request) -> str:
    raw = request.headers.get(CF_CONNECTING_IP_HEADER, "").strip()
    if raw:
        try:
            return str(ipaddress.ip_address(raw))
        except ValueError:
            pass
    return request.client.host if request.client else "unknown"
