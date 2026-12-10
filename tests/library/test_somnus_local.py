"""Unit and integration tests for the somnus_local client library."""

from __future__ import annotations

import asyncio
import copy
from dataclasses import FrozenInstanceError
import json
import pickle
from types import MappingProxyType
from typing import Any

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from custom_components.somnus.somnus_local import (
    DEFAULT_PORT,
    DEFAULT_TIMEOUT,
    TARGET_MAX_C,
    TARGET_MIN_C,
    PadState,
    Side,
    SideState,
    SomnusClient,
    SomnusConnectionError,
    SomnusHTTPError,
    SomnusProtocolError,
    SomnusRequestError,
    SomnusServerError,
    SomnusTimeoutError,
    SomnusValidationError,
    SomnusZoneModeError,
    ZoneMode,
    __version__,
    endpoint_key,
    normalize_host,
)
from custom_components.somnus.somnus_local.client import _build_base_url, _extract_error_message
from somnus_fake.pytest_plugin import RunningFakePad


async def test_get_state_matches_fake_capture(fake_pad: RunningFakePad) -> None:
    """get_state() returns a PadState equal field-by-field to the captured body."""
    async with SomnusClient(fake_pad.host, fake_pad.port) as client:
        assert client.host == fake_pad.host
        assert client.port == fake_pad.port
        assert client.zone_mode is ZoneMode.SINGLE
        assert client.request_timeout == DEFAULT_TIMEOUT
        state = await client.get_state()

    expected = PadState(
        zones={
            Side.ZONE_1: SideState(
                is_on=False,
                target_temperature=13.89,
                current_temperature=18.212066,
                water_low=False,
            ),
            Side.ZONE_2: SideState(
                is_on=False,
                target_temperature=13.89,
                current_temperature=17.032196,
                water_low=False,
            ),
        },
        error=False,
    )
    assert state == expected
    assert state.zone(Side.ZONE_1) == expected.zones[Side.ZONE_1]
    assert state.zone(Side.ZONE_2) == expected.zones[Side.ZONE_2]
    assert state.to_dict()["zones"]["side0"]["target_temperature"] == 13.89
    assert __version__ == "0.1.0"
    assert DEFAULT_PORT == 8080


async def test_null_current_temperature(fake_pad: RunningFakePad) -> None:
    """A null current_t parses to None without error."""
    fake_pad.pad.set_current("side0", None)
    async with SomnusClient(fake_pad.host, fake_pad.port) as client:
        state = await client.get_state()
    assert state.zone(Side.ZONE_1).current_temperature is None
    assert state.zone(Side.ZONE_2).current_temperature == pytest.approx(17.032196)


def test_extra_unknown_keys_ignored() -> None:
    """Extra unknown keys at top level and inside side objects are ignored."""
    body = {
        "side0": {
            "is_wl_low": False,
            "is_on": True,
            "current_t": 21.5,
            "target_t": 20,
            "future_sensor": 99,
        },
        "side1": {
            "is_wl_low": True,
            "is_on": False,
            "current_t": None,
            "target_t": 19.5,
            "extra_flag": "ok",
        },
        "error": False,
        "firmware_version": "2.0.0",
    }
    state = PadState.from_dict(body)
    assert state.zone(Side.ZONE_1).is_on is True
    assert state.zone(Side.ZONE_1).target_temperature == 20.0
    assert state.zone(Side.ZONE_2).water_low is True
    assert state.zone(Side.ZONE_2).current_temperature is None
    assert state.error is False


@pytest.mark.parametrize(
    "bad_body",
    [
        "not-a-dict",
        {
            "side0": {"is_wl_low": False, "is_on": False, "current_t": 20.0, "target_t": 20.0},
            "error": False,
        },
        {"side0": 13.89, "side1": {}, "error": False},
        {
            "side0": {"is_wl_low": False, "is_on": False, "target_t": 20.0},
            "side1": {"is_wl_low": False, "is_on": False, "current_t": 20.0, "target_t": 20.0},
            "error": False,
        },
        {
            "side0": {"is_wl_low": False, "is_on": False, "current_t": 20.0},
            "side1": {"is_wl_low": False, "is_on": False, "current_t": 20.0, "target_t": 20.0},
            "error": False,
        },
        {
            "side0": {"is_wl_low": False, "current_t": 20.0, "target_t": 20.0},
            "side1": {"is_wl_low": False, "is_on": False, "current_t": 20.0, "target_t": 20.0},
            "error": False,
        },
        {
            "side0": {"is_wl_low": "no", "is_on": False, "current_t": 20.0, "target_t": 20.0},
            "side1": {"is_wl_low": False, "is_on": False, "current_t": 20.0, "target_t": 20.0},
            "error": False,
        },
        {
            "side0": {"is_wl_low": False, "is_on": False, "current_t": True, "target_t": 20.0},
            "side1": {"is_wl_low": False, "is_on": False, "current_t": 20.0, "target_t": 20.0},
            "error": False,
        },
        {
            "side0": {
                "is_wl_low": False,
                "is_on": False,
                "current_t": float("nan"),
                "target_t": 20.0,
            },
            "side1": {"is_wl_low": False, "is_on": False, "current_t": 20.0, "target_t": 20.0},
            "error": False,
        },
        {
            "side0": {"is_wl_low": False, "is_on": False, "current_t": 20.0, "target_t": 20.0},
            "side1": {"is_wl_low": False, "is_on": False, "current_t": 20.0, "target_t": 20.0},
            "error": "false",
        },
        {
            "side0": {"is_wl_low": False, "is_on": False, "current_t": 20.0, "target_t": 20.0},
            "side1": {"is_wl_low": False, "is_on": False, "current_t": 20.0, "target_t": 20.0},
        },
    ],
)
def test_protocol_errors_on_malformed_dict(bad_body: Any) -> None:
    """Missing keys or wrong types raise SomnusProtocolError."""
    with pytest.raises(SomnusProtocolError):
        PadState.from_dict(bad_body)


def test_models_are_frozen_hashable_copyable_and_picklable() -> None:
    """SideState/PadState are frozen, hashable, copyable, and ignore proxy mutation."""
    side1 = SideState(
        is_on=True, target_temperature=20.0, current_temperature=21.0, water_low=False
    )
    side2 = SideState(
        is_on=False, target_temperature=18.5, current_temperature=None, water_low=True
    )
    backing = {Side.ZONE_1: side1, Side.ZONE_2: side2}
    state = PadState(zones=backing, error=False)
    # Passing a MappingProxyType over a caller-owned dict must copy so backing mutations cannot
    # alter the snapshot or its hash.
    state_from_proxy = PadState(zones=MappingProxyType(backing), error=False)
    original_hash = hash(state_from_proxy)
    backing.clear()
    assert hash(state_from_proxy) == original_hash
    assert state_from_proxy.zone(Side.ZONE_1) == side1
    # Different insertion order produces equal state and identical hash.
    state_reordered = PadState(zones={Side.ZONE_2: side2, Side.ZONE_1: side1}, error=False)
    assert state_from_proxy == state == state_reordered
    assert hash(state) == hash(state_from_proxy) == hash(state_reordered)
    assert copy.deepcopy(state) == state
    assert pickle.loads(pickle.dumps(state)) == state
    with pytest.raises(FrozenInstanceError):
        side1.is_on = False  # type: ignore[misc]
    with pytest.raises(TypeError):
        state.zones[Side.ZONE_1] = side1  # type: ignore[index]


@pytest.mark.parametrize("overflow_field", ["target_t", "current_t"])
def test_numeric_overflow_in_state_raises_protocol_error(overflow_field: str) -> None:
    """An integer outside float range in decoded state raises SomnusProtocolError (no I/O)."""
    side: dict[str, Any] = {
        "is_wl_low": False,
        "is_on": True,
        "current_t": 20.0,
        "target_t": 20.0,
    }
    side[overflow_field] = 10**320
    with pytest.raises(SomnusProtocolError):
        PadState.from_dict({"side0": side, "side1": side, "error": False})


async def test_numeric_overflow_in_target_raises_validation_error() -> None:
    """An integer outside float range in set_target_temperature raises SomnusValidationError."""
    async with SomnusClient("127.0.0.1", 9) as client:
        with pytest.raises(SomnusValidationError):
            await client.set_target_temperature({Side.ZONE_1: 10**320})


async def test_zone_mode_normalization_and_no_io_guard() -> None:
    """zone_mode is normalized at construction and zone-2 writes require ZoneMode.DUAL."""
    # Serialized "single" normalizes to ZoneMode.SINGLE and blocks zone-2 writes without I/O.
    async with SomnusClient("127.0.0.1", 9, zone_mode="single") as single_str:
        assert single_str.zone_mode is ZoneMode.SINGLE
        with pytest.raises(SomnusZoneModeError):
            await single_str.set_power({Side.ZONE_2: True})
        with pytest.raises(SomnusZoneModeError):
            await single_str.set_target_temperature({Side.ZONE_2: 20.0})

    # Enum ZoneMode.SINGLE blocks zone-2 writes without I/O.
    async with SomnusClient("127.0.0.1", 9, zone_mode=ZoneMode.SINGLE) as single_enum:
        assert single_enum.zone_mode is ZoneMode.SINGLE
        with pytest.raises(SomnusZoneModeError):
            await single_enum.set_power({Side.ZONE_2: False})

    # Serialized "dual" and ZoneMode.DUAL normalize to ZoneMode.DUAL and allow zone-2 validation.
    async with SomnusClient("127.0.0.1", 9, zone_mode="dual") as dual_str:
        assert dual_str.zone_mode is ZoneMode.DUAL
        dual_str._validate_sides({Side.ZONE_2: True})

    async with SomnusClient("127.0.0.1", 9, zone_mode=ZoneMode.DUAL) as dual_enum:
        assert dual_enum.zone_mode is ZoneMode.DUAL
        dual_enum._validate_sides({Side.ZONE_2: True})

    # Unknown strings and non-string values are rejected at construction.
    for bad_mode in ("unknown", "SINGLE", "", None, 123):
        with pytest.raises(SomnusValidationError):
            SomnusClient("127.0.0.1", 9, zone_mode=bad_mode)  # type: ignore[arg-type]


async def test_set_target_temperature_and_power(fake_pad: RunningFakePad) -> None:
    """Writes send exact payloads and return parsed state with no extra GET."""
    async with SomnusClient(fake_pad.host, fake_pad.port) as client:
        state = await client.set_target_temperature({Side.ZONE_1: 18.556})
        assert state.zone(Side.ZONE_1).target_temperature == 18.56
        assert len(fake_pad.pad.requests) == 1
        assert fake_pad.pad.requests[0].method == "POST"
        assert fake_pad.pad.requests[0].path == "/api/target_t"
        assert fake_pad.pad.requests[0].body == {"side0": {"target_t": 18.56}}

        state = await client.set_target_temperature({Side.ZONE_1: 18.5})
        assert fake_pad.pad.requests[1].body == {"side0": {"target_t": 18.5}}

        state = await client.set_power({Side.ZONE_1: True})
        assert state.zone(Side.ZONE_1).is_on is True
        assert len(fake_pad.pad.requests) == 3
        assert fake_pad.pad.requests[2].method == "POST"
        assert fake_pad.pad.requests[2].path == "/api/power"
        assert fake_pad.pad.requests[2].body == {"side0": {"is_on": True}}


async def test_validation_before_io_and_boundary_temperatures(
    fake_pad: RunningFakePad,
) -> None:
    """Out-of-range, non-finite, empty, and wrong-type inputs fail without I/O."""
    async with SomnusClient(fake_pad.host, fake_pad.port) as client:
        for bad_temp in (11.99, 42.31, float("nan"), float("inf"), float("-inf")):
            with pytest.raises(SomnusValidationError):
                await client.set_target_temperature({Side.ZONE_1: bad_temp})

        with pytest.raises(SomnusValidationError):
            await client.set_target_temperature({Side.ZONE_1: True})  # type: ignore[dict-item]
        with pytest.raises(SomnusValidationError):
            await client.set_target_temperature({})
        with pytest.raises(SomnusValidationError):
            await client.set_power({})
        with pytest.raises(SomnusValidationError):
            await client.set_power({Side.ZONE_1: 1})  # type: ignore[dict-item]
        with pytest.raises(SomnusValidationError):
            await client.set_power({"side0": True})  # type: ignore[dict-item]

        assert fake_pad.pad.requests == []

        state_low = await client.set_target_temperature({Side.ZONE_1: TARGET_MIN_C})
        assert state_low.zone(Side.ZONE_1).target_temperature == 12.0
        state_high = await client.set_target_temperature({Side.ZONE_1: TARGET_MAX_C})
        assert state_high.zone(Side.ZONE_1).target_temperature == 42.3
        # Rounding runs before range check so unit-conversion jitter is accepted.
        state_rounded_high = await client.set_target_temperature({Side.ZONE_1: 42.3000000001})
        assert state_rounded_high.zone(Side.ZONE_1).target_temperature == 42.3
        assert fake_pad.pad.requests[-1].body == {"side0": {"target_t": 42.3}}
        state_rounded_low = await client.set_target_temperature({Side.ZONE_1: 11.999})
        assert state_rounded_low.zone(Side.ZONE_1).target_temperature == 12.0
        assert fake_pad.pad.requests[-1].body == {"side0": {"target_t": 12.0}}


async def test_zone_mode_guard_and_dual_two_side_write(fake_pad: RunningFakePad) -> None:
    """SINGLE rejects ZONE_2 with no I/O; DUAL writes both sides in one request."""
    async with SomnusClient(fake_pad.host, fake_pad.port, zone_mode=ZoneMode.SINGLE) as single:
        with pytest.raises(SomnusZoneModeError):
            await single.set_power({Side.ZONE_2: True})
        with pytest.raises(SomnusZoneModeError):
            await single.set_target_temperature({Side.ZONE_1: 20.0, Side.ZONE_2: 21.0})
        assert fake_pad.pad.requests == []

    async with SomnusClient(fake_pad.host, fake_pad.port, zone_mode=ZoneMode.DUAL) as dual:
        state = await dual.set_power({Side.ZONE_1: True, Side.ZONE_2: True})
        assert state.zone(Side.ZONE_1).is_on is True
        assert state.zone(Side.ZONE_2).is_on is True
        assert len(fake_pad.pad.requests) == 1
        assert fake_pad.pad.requests[0].body == {
            "side0": {"is_on": True},
            "side1": {"is_on": True},
        }


async def test_http_errors_timeout_and_connection_refused(
    fake_pad: RunningFakePad,
    socket_enabled: None,
) -> None:
    """400, 500, 404, non-JSON, timeout, refused, and zero retries."""
    app = web.Application()

    async def handle_400(_request: web.Request) -> web.Response:
        return web.Response(
            status=400,
            text=json.dumps({"error": "side0 must be an object"}),
            content_type="application/json",
        )

    async def handle_404(_request: web.Request) -> web.Response:
        return web.Response(status=404, text="Not Found")

    async def handle_non_json(_request: web.Request) -> web.Response:
        return web.Response(status=200, text="<html>not json</html>")

    app.router.add_get("/api/state", handle_400)
    srv_400 = TestServer(app, host="127.0.0.1")
    await srv_400.start_server()
    try:
        async with SomnusClient("127.0.0.1", srv_400.port) as client:
            with pytest.raises(SomnusRequestError) as err_400:
                await client.get_state()
            assert err_400.value.message == "side0 must be an object"
    finally:
        await srv_400.close()

    app_404 = web.Application()
    app_404.router.add_get("/api/state", handle_404)
    srv_404 = TestServer(app_404, host="127.0.0.1")
    await srv_404.start_server()
    try:
        async with SomnusClient("127.0.0.1", srv_404.port) as client:
            with pytest.raises(SomnusHTTPError) as err_404:
                await client.get_state()
            assert err_404.value.status == 404
    finally:
        await srv_404.close()

    app_bad = web.Application()
    app_bad.router.add_get("/api/state", handle_non_json)
    srv_bad = TestServer(app_bad, host="127.0.0.1")
    await srv_bad.start_server()
    try:
        async with SomnusClient("127.0.0.1", srv_bad.port) as client:
            with pytest.raises(SomnusProtocolError):
                await client.get_state()
    finally:
        await srv_bad.close()

    # 500 + no retries
    fake_pad.pad.fail_next(1, status=500)
    async with SomnusClient(fake_pad.host, fake_pad.port, request_timeout=0.15) as client:
        with pytest.raises(SomnusServerError):
            await client.set_power({Side.ZONE_1: True})
        assert len(fake_pad.pad.requests) == 1

        # Timeout
        fake_pad.pad.set_hang(True)
        try:
            with pytest.raises(SomnusTimeoutError):
                await client.get_state()
        finally:
            fake_pad.pad.set_hang(False)

        # Connection refused
        await fake_pad.stop()
        with pytest.raises(SomnusConnectionError):
            await client.get_state()


async def test_concurrent_requests_never_overlap(socket_enabled: None) -> None:
    """Ten concurrent calls serialize so max in-flight requests at server is 1."""
    in_flight = 0
    max_in_flight = 0

    async def slow_state(_request: web.Request) -> web.Response:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1
        return web.json_response(
            {
                "side0": {
                    "is_wl_low": False,
                    "is_on": False,
                    "current_t": 20.0,
                    "target_t": 19.0,
                },
                "side1": {
                    "is_wl_low": False,
                    "is_on": False,
                    "current_t": 20.0,
                    "target_t": 19.0,
                },
                "error": False,
            }
        )

    app = web.Application()
    app.router.add_get("/api/state", slow_state)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    try:
        async with SomnusClient("127.0.0.1", server.port) as client:
            results = await asyncio.gather(*(client.get_state() for _ in range(10)))
        assert len(results) == 10
        assert max_in_flight == 1
    finally:
        await server.close()


async def test_session_ownership_and_helpers(fake_pad: RunningFakePad) -> None:
    """Injected session is never closed; owned session closes cleanly and idempotently."""
    async with aiohttp.ClientSession() as external_session:
        client = SomnusClient(fake_pad.host, fake_pad.port, session=external_session)
        await client.get_state()
        await client.close()
        assert not external_session.closed

    owned = SomnusClient(fake_pad.host, fake_pad.port)
    await owned.get_state()
    await owned.close()
    await owned.close()  # idempotent

    # Also close before any session was created
    unused = SomnusClient(fake_pad.host, fake_pad.port)
    await unused.close()

    # Close when owned session was already closed externally
    preclosed = SomnusClient(fake_pad.host, fake_pad.port)
    await preclosed.get_state()
    assert preclosed._session is not None
    await preclosed._session.close()
    await preclosed.close()

    # Using a closed client raises instead of opening a new session.
    with pytest.raises(SomnusConnectionError):
        await owned.get_state()
    assert owned._session is None

    # Helpers edge cases
    assert str(_build_base_url("::1", 8080)) == "http://[::1]:8080"
    assert str(_build_base_url("[::1]", 8080)) == "http://[::1]:8080"
    assert normalize_host(" [2001:db8::1] ") == "2001:db8::1"
    assert str(_build_base_url("192.0.2.5", 8080)) == "http://192.0.2.5:8080"
    assert _extract_error_message(b"", "fallback") == "fallback"
    assert _extract_error_message(b"   ", "fallback") == "fallback"
    assert _extract_error_message(b"plain error", "fallback") == "plain error"
    assert _extract_error_message(b'{"other": 1}', "fallback") == '{"other": 1}'
    assert _extract_error_message(b"\xff\xfe", "fallback") == "\ufffd\ufffd"
    assert str(SomnusHTTPError(502)) == "HTTP 502"
    assert str(SomnusHTTPError(502, "bad gateway")) == "HTTP 502: bad gateway"


@pytest.mark.parametrize(
    ("host", "port"),
    [
        ("", 8080),
        ("   ", 8080),
        ("http://192.0.2.5", 8080),
        ("192.0.2.5:8080", 8080),
        ("pad.local/x?", 8080),
        ("pad.local#frag", 8080),
        ("user@pad.local", 8080),
        ("127.0.0.1:8080/x?y=", 9),
        ("[]", 8080),
        ("[127.0.0.1]", 8080),
        ("[pad.local]", 8080),
        ("[::1]:8080", 8080),
        ("[::1", 8080),
        ("::1]", 8080),
        (".", 8080),
        ("..", 8080),
        ("pad.local..", 8080),
        ("fe80::1%eth0/bad", 8080),
        ("127.0.0.1", 0),
        ("127.0.0.1", 65536),
        ("127.0.0.1", True),
    ],
)
def test_invalid_host_or_port_rejected(host: str, port: Any) -> None:
    """Invalid host strings (including dots and bad brackets) and ports raise error."""
    with pytest.raises(SomnusValidationError):
        SomnusClient(host, port)
    with pytest.raises(SomnusValidationError):
        endpoint_key(host, port)


@pytest.mark.parametrize(
    ("raw_host", "port", "expected"),
    [
        ("Pad.Local", 8080, ("pad.local", 8080)),
        ("pad.local", 8080, ("pad.local", 8080)),
        ("PAD.LOCAL.", 8080, ("pad.local", 8080)),
        ("  Pad.Local.  ", 8081, ("pad.local", 8081)),
        ("127.0.0.1", 8080, ("127.0.0.1", 8080)),
        ("127.0.0.1.", 8080, ("127.0.0.1", 8080)),
        ("[0:0:0:0:0:0:0:1]", 8080, ("::1", 8080)),
        ("0:0:0:0:0:0:0:1", 8080, ("::1", 8080)),
        ("[::1]", 8080, ("::1", 8080)),
        ("::1", 8080, ("::1", 8080)),
        ("[2001:0DB8:0000:0000::0001]", 9000, ("2001:db8::1", 9000)),
        ("2001:db8::1", 9000, ("2001:db8::1", 9000)),
        ("[FE80:0::1%eth0]", 8080, ("fe80::1%eth0", 8080)),
        ("fe80::1%eth0", 8080, ("fe80::1%eth0", 8080)),
        ("FE80:0::1%Eth0", 8080, ("fe80::1%Eth0", 8080)),
        ("::ffff:c000:201", 8080, ("::ffff:192.0.2.1", 8080)),
        ("::ffff:192.0.2.1", 8080, ("::ffff:192.0.2.1", 8080)),
    ],
)
def test_endpoint_key_canonicalizes_hosts_and_ports(
    raw_host: str, port: int, expected: tuple[str, int]
) -> None:
    """endpoint_key and normalize_host produce one canonical key per transport endpoint."""
    assert endpoint_key(raw_host, port) == expected
    assert normalize_host(raw_host) == expected[0]
    client = SomnusClient(raw_host, port)
    assert (client.host, client.port) == expected
    assert endpoint_key("Pad.Local") == ("pad.local", DEFAULT_PORT)
    assert endpoint_key("fe80::1%eth0", 8080) != endpoint_key("fe80::1%eth1", 8080)
    assert endpoint_key("pad.local", 8080) != endpoint_key("pad.local", 8081)


async def test_bracketed_ipv6_client_normalizes_and_builds_url() -> None:
    """Bracketed IPv6 literals normalize to bare host and build valid bracketed HTTP URLs."""
    async with SomnusClient("[::1]", 8080) as client:
        assert client.host == "::1"
        assert str(client._base_url) == "http://[::1]:8080"
        assert str(client._base_url.with_path("/api/state")) == "http://[::1]:8080/api/state"

    async with SomnusClient(" [2001:db8::1] ", 8081) as client2:
        assert client2.host == "2001:db8::1"
        assert str(client2._base_url) == "http://[2001:db8::1]:8081"


async def test_redirects_are_not_followed(socket_enabled: None) -> None:
    """HTTP 3xx responses raise SomnusHTTPError and never contact the redirect target."""
    other_seen: list[tuple[str, str, bytes]] = []

    async def other_handler(request: web.Request) -> web.Response:
        other_seen.append((request.method, request.path, await request.read()))
        return web.json_response({"error": False})

    other_app = web.Application()
    other_app.router.add_route("*", "/{tail:.*}", other_handler)
    other_server = TestServer(other_app, host="127.0.0.1")
    await other_server.start_server()

    async def redirect_handler(_request: web.Request) -> web.Response:
        raise web.HTTPTemporaryRedirect(f"http://127.0.0.1:{other_server.port}/elsewhere")

    pad_app = web.Application()
    pad_app.router.add_route("*", "/{tail:.*}", redirect_handler)
    pad_server = TestServer(pad_app, host="127.0.0.1")
    await pad_server.start_server()
    try:
        async with SomnusClient("127.0.0.1", pad_server.port) as client:
            with pytest.raises(SomnusHTTPError) as post_err:
                await client.set_target_temperature({Side.ZONE_1: 30.0})
            assert post_err.value.status == 307

            with pytest.raises(SomnusHTTPError) as get_err:
                await client.get_state()
            assert get_err.value.status == 307

        assert other_seen == []
    finally:
        await pad_server.close()
        await other_server.close()


@pytest.mark.parametrize(
    "body",
    [b"\xff\xfe\xfa", b"[" * 200_000],
    ids=["non_utf8", "deep_json"],
)
async def test_bad_response_bodies_raise_protocol_error(
    socket_enabled: None,
    body: bytes,
) -> None:
    """Non-UTF-8 and deeply nested JSON bodies raise SomnusProtocolError."""

    async def pad_handler(_request: web.Request) -> web.Response:
        return web.Response(body=body, content_type="application/json")

    app = web.Application()
    app.router.add_get("/api/state", pad_handler)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    try:
        async with SomnusClient("127.0.0.1", server.port) as client:
            with pytest.raises(SomnusProtocolError):
                await client.get_state()
    finally:
        await server.close()


@pytest.mark.parametrize(
    "bad_host",
    ["xn--x", "xn--", "\ud800.local", ["pad.local"], 123],
    ids=["incomplete_punycode", "empty_punycode", "lone_surrogate", "list_host", "int_host"],
)
def test_invalid_idna_and_non_string_hosts_raise_validation_error(bad_host: Any) -> None:
    """Invalid IDNA labels and non-string hosts raise SomnusValidationError."""
    with pytest.raises(SomnusValidationError):
        normalize_host(bad_host)
    with pytest.raises(SomnusValidationError):
        endpoint_key(bad_host, DEFAULT_PORT)
