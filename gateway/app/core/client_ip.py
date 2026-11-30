"""IP real del cliente y esquema detrás del túnel de Cloudflare.

El tráfico público entra por cloudflared, que se conecta al puerto del Gateway
publicado sólo en loopback; dentro del contenedor la conexión llega desde
loopback o desde el bridge de Docker (red privada). Cloudflare fija
``CF-Connecting-IP`` con la IP que vio y pisa la que mande el cliente.

``TrustedProxyMiddleware`` reemplaza ``--proxy-headers`` de uvicorn: sólo si la
conexión viene de un proxy de confianza (``FORWARDED_ALLOW_IPS``) toma la IP del
cliente de ``CF-Connecting-IP`` y el esquema de ``X-Forwarded-Proto``. Desde
cualquier otro origen ignora esos encabezados, así nadie que llegue directo al
puerto elige su IP. ``X-Forwarded-For`` nunca se usa: Cloudflare conserva lo que
manda el cliente.
"""

from __future__ import annotations

import ipaddress
from typing import Any, Iterable

from starlette.requests import Request

CF_CONNECTING_IP_HEADER = b"cf-connecting-ip"
FORWARDED_PROTO_HEADER = b"x-forwarded-proto"

_Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_trusted_proxies(value: str) -> tuple[_Network, ...]:
    """Lista separada por comas de IPs o CIDR. ``*`` no se acepta."""
    networks: list[_Network] = []
    for item in (part.strip() for part in value.split(",")):
        if not item:
            continue
        if item == "*":
            raise ValueError("FORWARDED_ALLOW_IPS no admite '*'")
        networks.append(ipaddress.ip_network(item, strict=False))
    return tuple(networks)


def _ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def _is_trusted(host: str, trusted: Iterable[_Network]) -> bool:
    address = _ip(host)
    if address is None:
        return False
    return any(address in network for network in trusted)


def _header(scope: dict[str, Any], name: bytes) -> str | None:
    for key, value in scope.get("headers") or ():
        if key.lower() == name:
            return value.decode("latin-1")
    return None


class TrustedProxyMiddleware:
    def __init__(self, app: Any, trusted_proxies: str) -> None:
        self.app = app
        self.trusted = parse_trusted_proxies(trusted_proxies)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] in ("http", "websocket"):
            client = scope.get("client")
            if client and _is_trusted(client[0], self.trusted):
                cf_ip = _ip(_header(scope, CF_CONNECTING_IP_HEADER) or "")
                if cf_ip is not None:
                    scope["client"] = (str(cf_ip), 0)
                proto = (_header(scope, FORWARDED_PROTO_HEADER) or "").split(",")[0].strip().lower()
                if proto in ("http", "https"):
                    if scope["type"] == "websocket":
                        proto = "wss" if proto == "https" else "ws"
                    scope["scheme"] = proto
        await self.app(scope, receive, send)


def client_ip(request: Request) -> str:
    """IP del cliente ya resuelta por ``TrustedProxyMiddleware``."""
    return request.client.host if request.client else "unknown"
