"""The single rule for instance names that reach the Gateway.

An instance name decides whose number, webhooks and keys a request touches, so
it is accepted only as plain ``[a-z0-9_]+`` ASCII, exactly as it was sent:
``%76ictima`` is decoded by the router into ``victima`` and must not get there.
"""
from __future__ import annotations

import re

from fastapi import HTTPException, Request

from app.core.logging import get_logger

logger = get_logger(__name__)

_INSTANCE_NAME = re.compile(r"[a-z0-9_]+")
_INVALID = "Nombre de instancia invalido"


def is_valid_instance_name(value: object) -> bool:
    return isinstance(value, str) and _INSTANCE_NAME.fullmatch(value) is not None


def validate_instance_name(value: object) -> str:
    """Return the name unchanged, or reject it: no trimming, no case folding, no Unicode."""
    if not is_valid_instance_name(value):
        logger.warning("invalid_instance_name")
        raise HTTPException(status_code=400, detail=_INVALID)
    return str(value)


def reject_unsafe_instance_name(request: Request) -> None:
    """App-wide dependency: every route with ``{instance_name}`` in its path.

    The decoded name must be valid and the path must arrive unencoded: no route
    with an instance name needs percent-encoding, and allowing it would let two
    spellings reach the same instance.
    """
    if "instance_name" not in request.path_params:
        return
    raw_path = request.scope.get("raw_path")
    if isinstance(raw_path, (bytes, bytearray)) and b"%" in raw_path:
        logger.warning("encoded_instance_path")
        raise HTTPException(status_code=400, detail=_INVALID)
    validate_instance_name(request.path_params["instance_name"])
