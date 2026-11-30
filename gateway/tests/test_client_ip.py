from __future__ import annotations

import asyncio
import re
from pathlib import Path

from starlette.requests import Request
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app import main
from app.core.client_ip import client_ip

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"


def _request(headers: dict[str, str] | None = None, client: tuple[str, int] | None = ("172.18.0.1", 5000)) -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": client,
    }
    return Request(scope)


def test_uses_cloudflare_connecting_ip() -> None:
    request = _request({"CF-Connecting-IP": "203.0.113.7", "X-Forwarded-For": "6.6.6.6"})
    assert client_ip(request) == "203.0.113.7"


def test_normalizes_ipv6() -> None:
    assert client_ip(_request({"CF-Connecting-IP": " 2001:DB8:0:0::1 "})) == "2001:db8::1"


def test_invalid_header_falls_back_to_connection() -> None:
    assert client_ip(_request({"CF-Connecting-IP": "6.6.6.6, 7.7.7.7"})) == "172.18.0.1"
    assert client_ip(_request({"CF-Connecting-IP": "no-es-ip"})) == "172.18.0.1"


def test_without_header_uses_connection() -> None:
    assert client_ip(_request()) == "172.18.0.1"
    assert client_ip(_request(client=None)) == "unknown"


def test_rate_limit_key_is_client_ip() -> None:
    assert main.limiter._key_func is client_ip


def _dockerfile_forwarded_allow_ips() -> str:
    text = DOCKERFILE.read_text(encoding="utf-8")
    match = re.search(r"^ENV FORWARDED_ALLOW_IPS=(\S+)$", text, re.MULTILINE)
    assert match, "el Dockerfile debe fijar FORWARDED_ALLOW_IPS"
    return match.group(1)


def test_dockerfile_never_trusts_every_proxy() -> None:
    cmd = [line for line in DOCKERFILE.read_text(encoding="utf-8").splitlines() if line.startswith("CMD ")]
    assert len(cmd) == 1
    assert "--proxy-headers" in cmd[0]
    assert "--forwarded-allow-ips" not in cmd[0]
    assert "*" not in _dockerfile_forwarded_allow_ips().split(",")


def _resolved_client(peer: str, forwarded_for: str) -> tuple[str, str]:
    seen: dict[str, object] = {}

    async def app(scope, receive, send) -> None:
        seen["client"] = scope["client"][0]
        seen["scheme"] = scope["scheme"]

    middleware = ProxyHeadersMiddleware(app, trusted_hosts=_dockerfile_forwarded_allow_ips())
    scope = {
        "type": "http",
        "scheme": "http",
        "client": (peer, 5000),
        "headers": [(b"x-forwarded-for", forwarded_for.encode()), (b"x-forwarded-proto", b"https")],
    }
    asyncio.run(middleware(scope, None, None))
    return str(seen["client"]), str(seen["scheme"])


def test_private_proxy_is_trusted_but_client_cannot_pick_its_ip() -> None:
    # Cloudflare conserva el X-Forwarded-For del cliente y agrega la IP real al final.
    assert _resolved_client("172.18.0.1", "6.6.6.6, 203.0.113.7") == ("203.0.113.7", "https")
    assert _resolved_client("127.0.0.1", "10.0.0.5, 203.0.113.7, 172.18.0.1") == ("203.0.113.7", "https")


def test_public_peer_is_not_trusted() -> None:
    assert _resolved_client("198.51.100.9", "6.6.6.6") == ("198.51.100.9", "http")
