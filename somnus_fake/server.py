"""A fake Somnus pad that serves the local HTTP API (OpenAPI 0.1.0) for tests and demos.

Fidelity notes. These behaviours were captured from a real pad in December 2026 and are
reproduced exactly: the state body shape and key order, Celsius floats, the 400 body for a
non-object side (``{"error": "side0 must be an object"}``), and 404 for ``/`` and ``/api/``.
Response headers match the same capture: ``Content-Type: application/json`` and
``Connection: close``, with no ``Server`` header. Other 400 messages are not documented by
Somnus and are written here in the same style; they are marked ASSUMED below. A client must not depend on the wording of any error message.

Test hooks. Every request is recorded in ``pad.requests``. Writes that send ``side1`` while the
pad is in single-zone mode are recorded in ``pad.single_zone_violations``: the OpenAPI document
says such writes are ignored or undefined, so a correct client never sends them.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web

TARGET_MIN_C = 12.0
TARGET_MAX_C = 42.3
SIDES = ("side0", "side1")
CONTENT_TYPE = "application/json"


@dataclass
class SideState:
    is_on: bool = False
    target_t: float = 13.89
    current_t: float | None = 18.212066
    is_wl_low: bool = False

    def as_json(self) -> dict[str, Any]:
        # Key order matches the real pad's response.
        current = None if self.current_t is None else round(self.current_t, 6)
        return {
            "is_wl_low": self.is_wl_low,
            "is_on": self.is_on,
            "current_t": current,
            "target_t": round(self.target_t, 2),
        }


@dataclass(frozen=True)
class RecordedRequest:
    method: str
    path: str
    body: Any


@dataclass
class FakeSomnusPad:
    """In-memory pad state plus fault injection controls."""

    single_zone: bool = False
    error: bool = False
    sides: dict[str, SideState] = field(
        default_factory=lambda: {
            "side0": SideState(current_t=18.212066),
            "side1": SideState(current_t=17.032196),
        }
    )
    drift_c_per_min: float = 0.5
    latency_s: float = 0.0
    # Optional raw GET response for firmware extensions and corrupt replies.
    state_body: bytes | None = None
    max_in_flight: int = 0
    _in_flight: int = 0
    requests: list[RecordedRequest] = field(default_factory=list)
    single_zone_violations: list[RecordedRequest] = field(default_factory=list)
    _fail_queue: list[int] = field(default_factory=list)
    _hang: bool = False

    # Fault injection -------------------------------------------------------------

    def fail_next(self, count: int = 1, status: int = 500) -> None:
        """Make the next ``count`` API requests answer ``status`` with an error body."""
        self._fail_queue.extend([status] * count)

    def set_hang(self, hang: bool) -> None:
        """While set, API requests never answer (the client must time out)."""
        self._hang = hang

    def set_water_low(self, side: str, low: bool) -> None:
        self.sides[side].is_wl_low = low

    def set_current(self, side: str, value: float | None) -> None:
        self.sides[side].current_t = value

    # Simulation -------------------------------------------------------------------

    def tick(self, seconds: float) -> None:
        """Move each powered side's water temperature toward its target."""
        step = self.drift_c_per_min * seconds / 60.0
        for side in self.sides.values():
            if not side.is_on or side.current_t is None:
                continue
            gap = side.target_t - side.current_t
            side.current_t += max(-step, min(step, gap))

    def state_json(self) -> dict[str, Any]:
        return {
            "side0": self.sides["side0"].as_json(),
            "side1": self.sides["side1"].as_json(),
            "error": self.error,
        }

    # Writes -----------------------------------------------------------------------

    def apply(self, field_name: str, payload: dict[str, Any]) -> None:
        """Apply a validated write, mirroring side0 to side1 in single-zone mode."""
        for side_name in SIDES:
            if side_name not in payload:
                continue
            if self.single_zone and side_name == "side1":
                # Undefined on the real pad; recorded so tests can assert it never happens.
                continue
            value = payload[side_name][field_name]
            targets = [side_name]
            if self.single_zone and side_name == "side0":
                targets.append("side1")
            for target in targets:
                side = self.sides[target]
                if field_name == "target_t":
                    side.target_t = min(TARGET_MAX_C, max(TARGET_MIN_C, float(value)))
                else:
                    side.is_on = bool(value)


def _json(data: Any, status: int = 200) -> web.Response:
    """A JSON response with exactly the real pad's Content-Type (no charset parameter)."""
    return web.Response(
        status=status,
        body=json.dumps(data).encode(),
        headers={"Content-Type": CONTENT_TYPE},
    )


def _error(status: int, message: str) -> web.Response:
    return _json({"error": message}, status)


def _validate(field_name: str, body: Any) -> str | None:
    """Return the pad's error message for an invalid write body, or None when valid."""
    if not isinstance(body, dict):
        return "body must be an object"  # ASSUMED wording
    present = [side for side in SIDES if side in body]
    if not present:
        return "side0 or side1 is required"  # ASSUMED wording
    for side in present:
        value = body[side]
        if not isinstance(value, dict):
            return f"{side} must be an object"  # CAPTURED from a real pad, 9 Dec 2026
        if field_name not in value:
            return f"{side}.{field_name} is required"  # ASSUMED wording
        field_value = value[field_name]
        if field_name == "is_on" and not isinstance(field_value, bool):
            return f"{side}.is_on must be a boolean"  # ASSUMED wording
        if field_name == "target_t" and (
            isinstance(field_value, bool) or not isinstance(field_value, (int, float))
        ):
            return f"{side}.target_t must be a number"  # ASSUMED wording
    return None


def build_app(pad: FakeSomnusPad, *, control: bool = False) -> web.Application:
    """Build the aiohttp application. ``control`` adds /_fake/* routes for demos."""

    async def gate(request: web.Request, body: Any) -> web.Response | None:
        pad.requests.append(RecordedRequest(request.method, request.path, body))
        if pad.latency_s:
            await asyncio.sleep(pad.latency_s)
        while pad._hang:
            await asyncio.sleep(0.05)
        if pad._fail_queue:
            return _error(pad._fail_queue.pop(0), "internal error")  # ASSUMED wording
        return None

    async def get_state(request: web.Request) -> web.Response:
        if (early := await gate(request, None)) is not None:
            return early
        if pad.state_body is not None:
            return web.Response(body=pad.state_body, content_type=CONTENT_TYPE)
        return _json(pad.state_json())

    def write_handler(field_name: str):
        async def handler(request: web.Request) -> web.Response:
            raw = await request.text()
            try:
                body: Any = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                body = raw
                if (early := await gate(request, body)) is not None:
                    return early
                return _error(400, "invalid JSON")  # ASSUMED wording
            if (early := await gate(request, body)) is not None:
                return early
            if (message := _validate(field_name, body)) is not None:
                return _error(400, message)
            if pad.single_zone and isinstance(body, dict) and "side1" in body:
                pad.single_zone_violations.append(
                    RecordedRequest(request.method, request.path, body)
                )
            pad.apply(field_name, body)
            return _json(pad.state_json())

        return handler

    @web.middleware
    async def close_every_connection(request: web.Request, handler: Any) -> web.StreamResponse:
        # The real pad answers HTTP/1.1 with "Connection: close" (captured 10 Dec 2026).
        pad._in_flight += 1
        pad.max_in_flight = max(pad._in_flight, pad.max_in_flight)
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            exc.force_close()
            raise
        finally:
            pad._in_flight -= 1
        response.force_close()
        return response

    async def drop_server_header(request: web.Request, response: web.StreamResponse) -> None:
        # The real pad sends no Server header.
        response.headers.pop("Server", None)

    app = web.Application(middlewares=[close_every_connection])
    app.on_response_prepare.append(drop_server_header)
    app.router.add_get("/api/state", get_state)
    app.router.add_post("/api/power", write_handler("is_on"))
    app.router.add_post("/api/target_t", write_handler("target_t"))
    if control:
        _add_control_routes(app, pad)
    return app


def _add_control_routes(app: web.Application, pad: FakeSomnusPad) -> None:
    """Demo-only routes to flip faults from a browser or curl. Never part of the real API."""

    async def control(request: web.Request) -> web.Response:
        body = await request.json()
        if "error" in body:
            pad.error = bool(body["error"])
        if "single_zone" in body:
            pad.single_zone = bool(body["single_zone"])
        for side in SIDES:
            if f"{side}_water_low" in body:
                pad.set_water_low(side, bool(body[f"{side}_water_low"]))
        if "fail_next" in body:
            pad.fail_next(int(body["fail_next"]))
        if "hang" in body:
            pad.set_hang(bool(body["hang"]))
        return _json(pad.state_json())

    app.router.add_post("/_fake/control", control)
