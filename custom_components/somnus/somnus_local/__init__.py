"""Async Python client for the Somnus sleep pad local HTTP API."""

from __future__ import annotations

from .client import DEFAULT_PORT, DEFAULT_TIMEOUT, SomnusClient, endpoint_key, normalize_host
from .exceptions import (
    SomnusConnectionError,
    SomnusError,
    SomnusHTTPError,
    SomnusProtocolError,
    SomnusRequestError,
    SomnusServerError,
    SomnusTimeoutError,
    SomnusValidationError,
    SomnusWriteCancelledError,
    SomnusZoneModeError,
)
from .models import TARGET_MAX_C, TARGET_MIN_C, PadState, Side, SideState, ZoneMode

__version__ = "0.1.0"

__all__ = [
    "DEFAULT_PORT",
    "DEFAULT_TIMEOUT",
    "TARGET_MAX_C",
    "TARGET_MIN_C",
    "PadState",
    "Side",
    "SideState",
    "SomnusClient",
    "SomnusConnectionError",
    "SomnusError",
    "SomnusHTTPError",
    "SomnusProtocolError",
    "SomnusRequestError",
    "SomnusServerError",
    "SomnusTimeoutError",
    "SomnusValidationError",
    "SomnusWriteCancelledError",
    "SomnusZoneModeError",
    "ZoneMode",
    "__version__",
    "endpoint_key",
    "normalize_host",
]
