from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from starlette.requests import Request

from app import main
from app.core.client_ip import TrustedProxyMiddleware, client_ip, parse_trusted_proxies

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"


def _dockerfile_forwarded_allow_ips() -> str:
    text = DOCKERFILE.read_text(encoding="utf-8")
    match = re.search(r"^ENV FORWARDED_ALLOW_IPS=(\S+)$", text, re.MULTILINE)
    assert match, "el Dockerfile debe fijar FORWARDED_ALLOW_IPS"
    return match.group(1)


def _resolve(peer: str | None, headers: dict[str, str] | None = None, *, kind: str = "http", trusted: str | None = None) -> tuple[str, str]:
    seen: dict[str, str] = {}

    async def app(scope, receive, send) -> None:
        request = Request(scope) if kind == "http" else None
        seen["client"] = client_ip(request) if request else scope["client"][0]
        seen["scheme"] = scope["scheme"]

    middleware = TrustedProxyMiddleware(app, trusted if trusted is not None else _dockerfile_forwarded_allow_ips())
    scope = {
        "type": kind,
        "scheme": "http" if kind == "http" else "ws",
        "method": "GET",
        "path": "/",
        "client": (peer, 5000) if peer else None,
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
    }
    asyncio.run(middleware(scope, None, None))
    return seen["client"], seen["scheme"]


CF = {"CF-Connecting-IP": "203.0.113.7", "X-Forwarded-For": "6.6.6.6, 203.0.113.7", "X-Forwarded-Proto": "https"}


def test_cloudflared_from_docker_bridge_or_loopback_is_trusted() -> None:
    assert _resolve("172.18.0.1", CF) == ("203.0.113.7", "https")
    assert _resolve("127.0.0.1", CF) == ("203.0.113.7", "https")
    assert _resolve("::ffff:172.18.0.1", CF) == ("203.0.113.7", "https")


def test_forged_header_from_untrusted_peer_is_ignored() -> None:
    forged = {"CF-Connecting-IP": "1.2.3.4", "X-Forwarded-For": "1.2.3.4", "X-Forwarded-Proto": "https"}
    assert _resolve("198.51.100.9", forged) == ("198.51.100.9", "http")
    assert _resolve("testclient", forged) == ("testclient", "http")


def test_x_forwarded_for_is_never_the_client_ip() -> None:
    assert _resolve("172.18.0.1", {"X-Forwarded-For": "6.6.6.6"}) == ("172.18.0.1", "http")


def test_invalid_cf_header_keeps_the_connection_ip() -> None:
    assert _resolve("172.18.0.1", {"CF-Connecting-IP": "6.6.6.6, 7.7.7.7"})[0] == "172.18.0.1"
    assert _resolve("172.18.0.1", {"CF-Connecting-IP": "no-es-ip"})[0] == "172.18.0.1"


def test_normalizes_ipv6_and_ignores_unknown_proto() -> None:
    assert _resolve("127.0.0.1", {"CF-Connecting-IP": " 2001:DB8:0:0::1 ", "X-Forwarded-Proto": "javascript"}) == ("2001:db8::1", "http")


def test_mapped_ipv4_and_proto_list() -> None:
    assert _resolve("127.0.0.1", {"CF-Connecting-IP": "::ffff:203.0.113.7", "X-Forwarded-Proto": "https, http"}) == ("203.0.113.7", "https")


def test_websocket_scheme() -> None:
    assert _resolve("127.0.0.1", {"X-Forwarded-Proto": "https"}, kind="websocket")[1] == "wss"


def test_without_client() -> None:
    assert _resolve(None, CF)[0] == "unknown"


def test_default_setting_trusts_only_loopback() -> None:
    assert _resolve("172.18.0.1", CF, trusted=main.settings.model_fields["forwarded_allow_ips"].default) == ("172.18.0.1", "http")


def test_wildcard_is_rejected() -> None:
    with pytest.raises(ValueError):
        parse_trusted_proxies("127.0.0.1,*")


def test_app_is_wrapped_and_rate_limit_uses_client_ip() -> None:
    assert isinstance(main.app, TrustedProxyMiddleware)
    assert main.limiter._key_func is client_ip


def test_dockerfile_disables_uvicorn_proxy_headers() -> None:
    cmd = [line for line in DOCKERFILE.read_text(encoding="utf-8").splitlines() if line.startswith("CMD ")]
    assert len(cmd) == 1
    assert "--no-proxy-headers" in cmd[0]
    assert "--forwarded-allow-ips" not in cmd[0]
    parse_trusted_proxies(_dockerfile_forwarded_allow_ips())
