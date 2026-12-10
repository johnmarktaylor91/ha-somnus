"""Async aiohttp client for the Somnus sleep pad local HTTP API."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import ipaddress
import json
import math
from typing import Any, Final, Self

import aiohttp
from yarl import URL

from .exceptions import (
    SomnusConnectionError,
    SomnusHTTPError,
    SomnusProtocolError,
    SomnusRequestError,
    SomnusServerError,
    SomnusTimeoutError,
    SomnusValidationError,
    SomnusWriteCancelledError,
    SomnusZoneModeError,
)
from .models import TARGET_MAX_C, TARGET_MIN_C, PadState, Side, ZoneMode

DEFAULT_PORT: Final[int] = 8080
DEFAULT_TIMEOUT: Final[float] = 5.0


def _parse_host_input(host: str) -> str:
    """Trim whitespace and canonicalize bracketed or bare IPv6 literals."""
    if not isinstance(host, str):
        raise SomnusValidationError(f"Invalid host: {host!r}")
    cleaned = host.strip()
    if not cleaned:
        raise SomnusValidationError(f"Invalid host: {host!r}")
    is_bracketed = cleaned.startswith("[") and cleaned.endswith("]")
    if is_bracketed:
        cleaned = cleaned[1:-1]
    if is_bracketed or ":" in cleaned:
        try:
            return ipaddress.IPv6Address(cleaned).compressed
        except ValueError as err:
            raise SomnusValidationError(f"Invalid host: {host!r}") from err
    return cleaned


def normalize_host(host: str) -> str:
    """Validate and canonicalize a host string.

    Returns bare compressed IPv6 (preserving scope ID), canonical IPv4, or a
    lowercased hostname with a single trailing dot removed.
    """
    cleaned = _parse_host_input(host)
    try:
        url = URL.build(scheme="http", host=cleaned, port=DEFAULT_PORT)
        canonical = url.host or ""
    except (ValueError, UnicodeError) as err:
        raise SomnusValidationError(f"Invalid host: {err}") from err
    if ":" not in canonical:
        canonical = canonical.removesuffix(".")
    if not canonical or canonical.endswith("."):
        raise SomnusValidationError(f"Invalid host: {host!r}")
    return canonical


def _normalize_port(port: int) -> int:
    """Validate that port is an integer in the TCP port range 1..65535."""
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise SomnusValidationError(f"Invalid port: {port!r}")
    return port


def endpoint_key(host: str, port: int = DEFAULT_PORT) -> tuple[str, int]:
    """Return the canonical (host, port) identity key for a Somnus pad endpoint."""
    return (normalize_host(host), _normalize_port(port))


def _normalize_zone_mode(zone_mode: ZoneMode | str) -> ZoneMode:
    """Validate and normalize zone_mode to a ZoneMode enum member."""
    if isinstance(zone_mode, ZoneMode):
        return zone_mode
    if isinstance(zone_mode, str):
        try:
            return ZoneMode(zone_mode)
        except ValueError as err:
            raise SomnusValidationError(f"Invalid zone_mode: {zone_mode!r}") from err
    raise SomnusValidationError(f"Invalid zone_mode: {zone_mode!r}")


def _build_base_url(host: str, port: int) -> URL:
    """Validate host and port and build the HTTP base URL using yarl."""
    canonical_host, canonical_port = endpoint_key(host, port)
    return URL.build(scheme="http", host=canonical_host, port=canonical_port)


def _extract_error_message(raw_body: bytes, fallback: str) -> str:
    """Extract the device's error string from a JSON error body if available."""
    raw_text = raw_body.decode("utf-8", errors="replace")
    if not raw_text:
        return fallback
    try:
        decoded = json.loads(raw_text)
    except ValueError, RecursionError:
        return raw_text.strip() or fallback
    if isinstance(decoded, Mapping):
        err_msg = decoded.get("error")
        if isinstance(err_msg, str):
            return err_msg
    return raw_text.strip() or fallback


class SomnusClient:
    """Async client for a Somnus sleep pad over its local HTTP API."""

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        *,
        session: aiohttp.ClientSession | None = None,
        zone_mode: ZoneMode | str = ZoneMode.SINGLE,
        request_timeout: float = DEFAULT_TIMEOUT,
        write_guard: Callable[[], None] | None = None,
    ) -> None:
        """Initialize the Somnus client."""
        canonical_host, canonical_port = endpoint_key(host, port)
        self._host = canonical_host
        self._port = canonical_port
        self._base_url = _build_base_url(canonical_host, canonical_port)
        self._session = session
        self._owns_session = session is None
        self._closed = False
        self._zone_mode = _normalize_zone_mode(zone_mode)
        self._request_timeout = request_timeout
        self._write_guard = write_guard
        self._lock = asyncio.Lock()
        self._write_tasks: set[asyncio.Task[tuple[int, bytes]]] = set()

    @property
    def host(self) -> str:
        """Return the configured host."""
        return self._host

    @property
    def port(self) -> int:
        """Return the configured port."""
        return self._port

    @property
    def zone_mode(self) -> ZoneMode:
        """Return the configured zone mode."""
        return self._zone_mode

    @property
    def request_timeout(self) -> float:
        """Return the per-request timeout in seconds."""
        return self._request_timeout

    async def __aenter__(self) -> Self:
        """Enter the async context manager."""
        return self

    async def __aexit__(self, *_: object) -> None:
        """Close an owned session on exit."""
        await self.close()

    async def close(self) -> None:
        """Close the HTTP session if this client created it."""
        self._closed = True
        if self._owns_session and self._session is not None:
            session = self._session
            self._session = None
            if not session.closed:
                await session.close()

    def _get_session(self) -> aiohttp.ClientSession:
        """Return the active ClientSession, creating one if owned and absent."""
        if self._closed:
            raise SomnusConnectionError("SomnusClient is closed")
        if self._session is None:
            self._session = aiohttp.ClientSession()
        return self._session

    def _validate_sides(self, values: Mapping[Side, Any]) -> None:
        """Validate write keys and enforce single-zone write protection."""
        if not values:
            raise SomnusValidationError("At least one zone must be specified")
        for side in values:
            if not isinstance(side, Side):
                raise SomnusValidationError(f"Invalid side: {side!r}")
            if side is Side.ZONE_2 and self._zone_mode is not ZoneMode.DUAL:
                raise SomnusZoneModeError("Zone 2 writes are not allowed in single-zone mode")

    async def get_state(self) -> PadState:
        """Fetch the current state of the pad."""
        return await self._request("GET", "/api/state")

    async def set_power(self, values: Mapping[Side, bool]) -> PadState:
        """Turn one or both zones on or off in a single POST request."""
        self._validate_sides(values)
        payload: dict[str, dict[str, bool]] = {}
        for side, is_on in values.items():
            if not isinstance(is_on, bool):
                raise SomnusValidationError(
                    f"Power value for {side.value} must be a bool, got {type(is_on).__name__}"
                )
            payload[side.value] = {"is_on": is_on}
        return await self._request("POST", "/api/power", payload=payload)

    async def set_target_temperature(self, values: Mapping[Side, float]) -> PadState:
        """Set target temperature in Celsius for one or both zones in a single POST."""
        self._validate_sides(values)
        payload: dict[str, dict[str, float]] = {}
        for side, temperature in values.items():
            if isinstance(temperature, bool) or not isinstance(temperature, (int, float)):
                raise SomnusValidationError(
                    f"Target temperature for {side.value} must be a number, "
                    f"got {type(temperature).__name__}"
                )
            try:
                temp_float = float(temperature)
            except OverflowError as err:
                raise SomnusValidationError(
                    f"Target temperature for {side.value} must be finite"
                ) from err
            if not math.isfinite(temp_float):
                raise SomnusValidationError(f"Target temperature for {side.value} must be finite")
            rounded = round(temp_float, 2)
            if not (TARGET_MIN_C <= rounded <= TARGET_MAX_C):
                raise SomnusValidationError(
                    f"Target temperature {temp_float} for {side.value} is outside "
                    f"[{TARGET_MIN_C}, {TARGET_MAX_C}] C"
                )
            payload[side.value] = {"target_t": rounded}
        return await self._request("POST", "/api/target_t", payload=payload)

    def _check_write_guard(self, method: str) -> None:
        """Run the optional write guard immediately before sending a mutating request."""
        if method != "GET" and self._write_guard is not None:
            self._write_guard()

    def cancel_pending_writes(self) -> None:
        """Cancel every outstanding mutating request in the current event-loop step.

        Each cancelled write raises SomnusWriteCancelledError to its caller.
        """
        for task in tuple(self._write_tasks):
            task.cancel()

    async def _transport(
        self,
        method: str,
        url: URL,
        payload: dict[str, Any] | None,
        timeout: aiohttp.ClientTimeout,
    ) -> tuple[int, bytes]:
        """Send one HTTP request and return the status code and raw body."""
        session = self._get_session()
        try:
            async with session.request(
                method,
                url,
                json=payload,
                timeout=timeout,
                allow_redirects=False,
            ) as response:
                return response.status, await response.read()
        except TimeoutError as err:
            raise SomnusTimeoutError(
                f"Timed out after {self._request_timeout}s contacting {url}"
            ) from err
        except aiohttp.ClientError as err:
            raise SomnusConnectionError(f"Failed to contact {url}: {err}") from err

    async def _send(
        self,
        method: str,
        url: URL,
        payload: dict[str, Any] | None,
        timeout: aiohttp.ClientTimeout,
    ) -> tuple[int, bytes]:
        """Send a request, running each mutating one as a task that can be cancelled."""
        if method == "GET":
            return await self._transport(method, url, payload, timeout)
        task = asyncio.create_task(self._transport(method, url, payload, timeout))
        self._write_tasks.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            caller = asyncio.current_task()
            if task.cancelled() and caller is not None and not caller.cancelling():
                raise SomnusWriteCancelledError(f"Write to {url} was cancelled") from None
            raise
        finally:
            self._write_tasks.discard(task)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
    ) -> PadState:
        """Execute a single serialized HTTP request without retries."""
        url = self._base_url.with_path(path)
        timeout = aiohttp.ClientTimeout(total=self._request_timeout)
        async with self._lock:
            self._check_write_guard(method)
            status, raw_bytes = await self._send(method, url, payload, timeout)

        if status == 400:
            raise SomnusRequestError(_extract_error_message(raw_bytes, "Bad request"))
        if status == 500:
            raise SomnusServerError(_extract_error_message(raw_bytes, "Internal device error"))
        if status != 200:
            raise SomnusHTTPError(status, _extract_error_message(raw_bytes, ""))

        try:
            decoded = json.loads(raw_bytes)
        except (ValueError, RecursionError) as err:
            raise SomnusProtocolError("Response body is not valid JSON") from err
        return PadState.from_dict(decoded)
