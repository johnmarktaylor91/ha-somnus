"""Exercise the public client against a real HTTP transport."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from importlib import import_module
import json
from typing import Any

import pytest

from somnus_fake.pytest_plugin import RunningFakePad
from somnus_fake.server import RecordedRequest


@pytest.fixture
def api() -> Any:
    return import_module("custom_components.somnus.somnus_local")


@pytest.fixture
async def client(api: Any, fake_pad: RunningFakePad) -> AsyncIterator[Any]:
    async with api.SomnusClient(fake_pad.host, fake_pad.port) as connection:
        yield connection


def check_state(api: Any, state: Any, body: dict) -> None:
    assert isinstance(state, api.PadState)
    assert state.error is body["error"]
    assert set(state.zones) == {api.Side.ZONE_1, api.Side.ZONE_2}
    for side in api.Side:
        raw = body[side.value]
        expected = api.SideState(
            is_on=raw["is_on"],
            water_low=raw["is_wl_low"],
            current_temperature=raw["current_t"],
            target_temperature=raw["target_t"],
        )
        assert state.zone(side) == state.zones[side] == expected


async def test_state_matches_capture(api: Any, client: Any, fake_pad: RunningFakePad) -> None:
    check_state(api, await client.get_state(), fake_pad.pad.state_json())


async def test_null_current_temperature(api: Any, client: Any, fake_pad: RunningFakePad) -> None:
    fake_pad.pad.set_current("side0", None)
    assert (await client.get_state()).zone(api.Side.ZONE_1).current_temperature is None


async def test_unknown_fields_ignored(api: Any, client: Any, fake_pad: RunningFakePad) -> None:
    body = fake_pad.pad.state_json()
    body["firmware"] = [3]
    body["side1"]["future_flag"] = True
    fake_pad.pad.state_body = json.dumps(body).encode()
    check_state(api, await client.get_state(), fake_pad.pad.state_json())


@pytest.mark.parametrize("defect", ["missing_side1", "numeric_side0", "not_json"])
async def test_bad_response(api: Any, client: Any, fake_pad: RunningFakePad, defect: str) -> None:
    body = fake_pad.pad.state_json()
    if defect == "missing_side1":
        del body["side1"]
    if defect == "numeric_side0":
        body["side0"] = 13.89
    fake_pad.pad.state_body = b"{broken" if defect == "not_json" else json.dumps(body).encode()
    with pytest.raises(api.SomnusProtocolError):
        await client.get_state()


async def test_target_write_returns_state(api: Any, client: Any, fake_pad: RunningFakePad) -> None:
    fake_pad.pad.set_water_low("side1", True)
    state = await client.set_target_temperature({api.Side.ZONE_1: 18.5})
    assert fake_pad.pad.requests == [
        RecordedRequest("POST", "/api/target_t", {"side0": {"target_t": 18.5}})
    ]
    check_state(api, state, fake_pad.pad.state_json())


async def test_power_write(api: Any, client: Any, fake_pad: RunningFakePad) -> None:
    state = await client.set_power({api.Side.ZONE_1: True})
    assert fake_pad.pad.requests == [
        RecordedRequest("POST", "/api/power", {"side0": {"is_on": True}})
    ]
    assert fake_pad.pad.requests[0].body["side0"]["is_on"] is True
    check_state(api, state, fake_pad.pad.state_json())


@pytest.mark.parametrize("value", [11.99, 42.31, float("nan"), float("inf")])
async def test_rejects_before_io(
    api: Any, client: Any, fake_pad: RunningFakePad, value: float
) -> None:
    with pytest.raises(api.SomnusValidationError):
        await client.set_target_temperature({api.Side.ZONE_1: value})
    assert fake_pad.pad.requests == []


@pytest.mark.parametrize("value", [12.0, 42.3])
async def test_inclusive_limits(
    api: Any, client: Any, fake_pad: RunningFakePad, value: float
) -> None:
    await client.set_target_temperature({api.Side.ZONE_1: value})
    assert fake_pad.pad.requests == [
        RecordedRequest("POST", "/api/target_t", {"side0": {"target_t": value}})
    ]


@pytest.mark.parametrize(
    ("method", "value"), [("set_power", True), ("set_target_temperature", 18.5)]
)
@pytest.mark.parametrize("both", [False, True])
async def test_single_forbids_zone_two(
    api: Any,
    client: Any,
    fake_pad: RunningFakePad,
    method: str,
    value: bool | float,
    both: bool,
) -> None:
    values = {api.Side.ZONE_2: value}
    if both:
        values[api.Side.ZONE_1] = value
    with pytest.raises(api.SomnusZoneModeError):
        await getattr(client, method)(values)
    assert fake_pad.pad.requests == []


@pytest.mark.parametrize(
    ("method", "path", "key", "left", "right"),
    [
        ("set_power", "/api/power", "is_on", True, False),
        ("set_target_temperature", "/api/target_t", "target_t", 18.5, 21.5),
    ],
)
async def test_dual_batches_sides(
    api: Any,
    fake_pad: RunningFakePad,
    method: str,
    path: str,
    key: str,
    left: Any,
    right: Any,
) -> None:
    async with api.SomnusClient(
        fake_pad.host, fake_pad.port, zone_mode=api.ZoneMode.DUAL
    ) as client:
        await getattr(client, method)({api.Side.ZONE_1: left, api.Side.ZONE_2: right})
    assert fake_pad.pad.requests == [
        RecordedRequest("POST", path, {"side0": {key: left}, "side1": {key: right}})
    ]


@pytest.mark.parametrize(
    ("status", "error"),
    [(400, "SomnusRequestError"), (500, "SomnusServerError"), (404, "SomnusHTTPError")],
)
async def test_http_errors(
    api: Any, client: Any, fake_pad: RunningFakePad, status: int, error: str
) -> None:
    fake_pad.pad.fail_next(status=status)
    with pytest.raises(getattr(api, error)) as exc:
        await client.get_state()
    if status == 400:
        assert "internal error" in str(exc.value)
    if status == 404:
        assert exc.value.status == 404


async def test_timeout(api: Any, fake_pad: RunningFakePad) -> None:
    fake_pad.pad.set_hang(True)
    try:
        async with api.SomnusClient(fake_pad.host, fake_pad.port, request_timeout=0.1) as client:
            with pytest.raises(api.SomnusTimeoutError):
                async with asyncio.timeout(2):
                    await client.get_state()
    finally:
        fake_pad.pad.set_hang(False)


async def test_connection_refused(api: Any, client: Any, fake_pad: RunningFakePad) -> None:
    await fake_pad.stop()
    with pytest.raises(api.SomnusConnectionError):
        await client.get_state()


async def test_serializes_reads_and_writes(api: Any, client: Any, fake_pad: RunningFakePad) -> None:
    fake_pad.pad.latency_s = 0.02
    await asyncio.gather(
        *(
            client.get_state() if i % 2 else client.set_power({api.Side.ZONE_1: True})
            for i in range(10)
        )
    )
    assert fake_pad.pad.requests.count(RecordedRequest("GET", "/api/state", None)) == 5
    assert (
        fake_pad.pad.requests.count(
            RecordedRequest("POST", "/api/power", {"side0": {"is_on": True}})
        )
        == 5
    )
    assert len(fake_pad.pad.requests) == 10
    assert fake_pad.pad.max_in_flight == 1


async def test_failed_write_not_retried(api: Any, client: Any, fake_pad: RunningFakePad) -> None:
    fake_pad.pad.fail_next()
    with pytest.raises(api.SomnusServerError):
        await client.set_power({api.Side.ZONE_1: True})
    assert fake_pad.pad.requests == [
        RecordedRequest("POST", "/api/power", {"side0": {"is_on": True}})
    ]
