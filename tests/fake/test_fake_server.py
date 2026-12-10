"""Fidelity tests: the fake pad must answer like the real pad captured on 9 Dec 2026."""

from __future__ import annotations

import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from somnus_fake import FakeSomnusPad, build_app

REAL_STATE = (
    '{"side0": {"is_wl_low": false, "is_on": false, "current_t": 18.212066, "target_t": 13.89}, '
    '"side1": {"is_wl_low": false, "is_on": false, "current_t": 17.032196, "target_t": 13.89}, '
    '"error": false}'
)


@pytest.fixture
async def client():
    pad = FakeSomnusPad()
    async with TestClient(TestServer(build_app(pad))) as test_client:
        test_client.pad = pad
        yield test_client


async def test_state_matches_capture_byte_for_byte(client) -> None:
    resp = await client.get("/api/state")
    assert resp.status == 200
    assert await resp.text() == REAL_STATE


async def test_non_object_side_gives_captured_400(client) -> None:
    resp = await client.post("/api/target_t", data=json.dumps({"side0": 13.89}))
    assert resp.status == 400
    assert await resp.json() == {"error": "side0 must be an object"}


async def test_target_write_returns_full_state(client) -> None:
    resp = await client.post("/api/target_t", data=json.dumps({"side0": {"target_t": 13.89}}))
    assert resp.status == 200
    assert await resp.text() == REAL_STATE


@pytest.mark.parametrize("path", ["/", "/api/"])
async def test_root_paths_are_404(client, path: str) -> None:
    resp = await client.get(path)
    assert resp.status == 404


async def test_target_is_clamped(client) -> None:
    resp = await client.post("/api/target_t", data=json.dumps({"side1": {"target_t": 50}}))
    body = await resp.json()
    assert body["side1"]["target_t"] == 42.3
    resp = await client.post("/api/target_t", data=json.dumps({"side1": {"target_t": 3}}))
    assert (await resp.json())["side1"]["target_t"] == 12.0


async def test_single_zone_mirrors_side0_and_flags_side1(client) -> None:
    client.pad.single_zone = True
    resp = await client.post("/api/power", data=json.dumps({"side0": {"is_on": True}}))
    body = await resp.json()
    assert body["side0"]["is_on"] is True and body["side1"]["is_on"] is True
    assert client.pad.single_zone_violations == []
    await client.post("/api/power", data=json.dumps({"side1": {"is_on": False}}))
    assert len(client.pad.single_zone_violations) == 1


async def test_fail_next_then_recovers(client) -> None:
    client.pad.fail_next(1, status=500)
    resp = await client.get("/api/state")
    assert resp.status == 500
    assert "error" in await resp.json()
    assert (await client.get("/api/state")).status == 200


def test_tick_moves_toward_target_without_overshoot() -> None:
    pad = FakeSomnusPad()
    pad.sides["side0"].is_on = True
    pad.sides["side0"].current_t = 20.0
    pad.sides["side0"].target_t = 19.0
    pad.drift_c_per_min = 0.5
    pad.tick(60)
    assert pad.sides["side0"].current_t == pytest.approx(19.5)
    pad.tick(600)
    assert pad.sides["side0"].current_t == pytest.approx(19.0)


async def test_headers_match_capture(client) -> None:
    resp = await client.get("/api/state")
    assert resp.headers["Content-Type"] == "application/json"
    assert resp.headers.get("Connection", "").lower() == "close"
    assert "Server" not in resp.headers
