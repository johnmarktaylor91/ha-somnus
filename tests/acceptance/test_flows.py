"""Config flows at the HA boundary."""

from __future__ import annotations

from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from somnus_fake import FakeSomnusPad, build_app
from somnus_fake.pytest_plugin import RunningFakePad
from somnus_fake.server import RecordedRequest

from .support import DOMAIN, MAC, entity_state, setup_pad

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


async def user(hass: HomeAssistant, port: int, mode: str = "single") -> dict[str, Any]:
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert flow["type"] == "form"
    return await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"host": "127.0.0.1", "port": port, "zone_mode": mode}
    )


async def dhcp(hass: HomeAssistant) -> dict[str, Any]:
    info = DhcpServiceInfo(
        ip="127.0.0.1", hostname="somnuslabsleeppad", macaddress=MAC.replace(":", "")
    )
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": "dhcp"}, data=info)


async def test_user_creates_entry(hass: HomeAssistant, fake_pad: RunningFakePad) -> None:
    flow = await user(hass, fake_pad.port, "dual")
    assert flow["type"] == "create_entry"
    entry = flow["result"]
    assert entry.title == "Somnus Sleep Pad"
    assert entry.data["host"] == fake_pad.host and entry.data["port"] == fake_pad.port
    assert entry.options["zone_mode"] == "dual"
    assert entry.unique_id is None
    assert RecordedRequest("GET", "/api/state", None) in fake_pad.pad.requests
    await hass.async_block_till_done()


async def test_stopped_pad(hass: HomeAssistant, fake_pad: RunningFakePad) -> None:
    await fake_pad.stop()
    flow = await user(hass, fake_pad.port)
    assert flow["type"] == "form"
    assert flow["errors"]["base"] == "cannot_connect"


async def test_wrong_device(hass: HomeAssistant, socket_enabled: None) -> None:
    paths = []

    async def missing(request: web.Request) -> web.Response:
        paths.append(request.path)
        return web.Response(status=404)

    app = web.Application()
    app.router.add_get("/api/state", missing)
    async with TestServer(app, host="127.0.0.1") as server:
        flow = await user(hass, server.port)
    assert flow["type"] == "form"
    assert flow["errors"]["base"] == "not_somnus"
    assert "/api/state" in paths


async def test_duplicate_manual_entry(hass: HomeAssistant, fake_pad: RunningFakePad) -> None:
    await setup_pad(hass, fake_pad)
    result = await user(hass, fake_pad.port)
    assert (result["type"], result["reason"]) == ("abort", "already_configured")


async def test_discovery_confirm(hass: HomeAssistant, socket_enabled: None) -> None:
    pad = FakeSomnusPad()
    # Claim the default port before the probe so only the owned fake can receive it.
    async with TestServer(build_app(pad), host="127.0.0.1", port=8080):
        flow = await dhcp(hass)
        assert flow["type"] == "form" and flow["step_id"] == "discovery_confirm"
        assert RecordedRequest("GET", "/api/state", None) in pad.requests
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {"zone_mode": "dual"}
        )
        assert result["type"] == "create_entry"
        assert result["result"].unique_id == MAC
        assert result["result"].options["zone_mode"] == "dual"
        await hass.async_block_till_done()


async def test_known_mac_changes_host(hass: HomeAssistant, fake_pad: RunningFakePad) -> None:
    # Seed an offline entry. The former IP is data only and is never contacted.
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MAC,
        data={"host": "127.0.0.2", "port": fake_pad.port},
        options={"zone_mode": "single"},
    )
    entry.add_to_hass(hass)
    result = await dhcp(hass)
    assert (result["type"], result["reason"]) == ("abort", "already_configured")
    assert entry.data["host"] == fake_pad.host
    assert entry.unique_id == MAC
    await hass.async_block_till_done()


async def test_adopts_manual_entry(hass: HomeAssistant, fake_pad: RunningFakePad) -> None:
    entry = await setup_pad(hass, fake_pad)
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )
    assert device is not None
    result = await dhcp(hass)
    assert (result["type"], result["reason"]) == ("abort", "already_configured")
    assert entry.unique_id == MAC
    await hass.async_block_till_done()
    assert (
        dr.async_get(hass)
        .async_get_device_by_identifier((DOMAIN, entry.entry_id), entry.entry_id)
        .id
        == device.id
    )


async def reconfigure(hass: HomeAssistant, entry: ConfigEntry, port: int) -> dict[str, Any]:
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
    )
    assert flow["type"] == "form"
    return await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"host": "127.0.0.1", "port": port}
    )


async def test_reconfigure_reloads_new_pad(hass: HomeAssistant, fake_pad: RunningFakePad) -> None:
    entry = await setup_pad(hass, fake_pad)
    other = FakeSomnusPad()
    other.sides["side0"].is_on = True
    async with TestServer(build_app(other), host=fake_pad.host) as server:
        result = await reconfigure(hass, entry, server.port)
        assert (result["type"], result["reason"]) == ("abort", "reconfigure_successful")
        await hass.async_block_till_done()
        assert entry.data["port"] == server.port
        assert entry.state is ConfigEntryState.LOADED
        assert entity_state(hass, entry, "side0_climate").state == "heat_cool"
        assert other.requests.count(RecordedRequest("GET", "/api/state", None)) >= 2


async def test_reconfigure_replaces_stored_host(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "127.0.0.2", "port": fake_pad.port},
        options={"zone_mode": "single"},
    )
    entry.add_to_hass(hass)
    result = await reconfigure(hass, entry, fake_pad.port)
    assert (result["type"], result["reason"]) == ("abort", "reconfigure_successful")
    await hass.async_block_till_done()
    assert entry.data["host"] == fake_pad.host
    assert entry.state is ConfigEntryState.LOADED


async def test_failed_probe_keeps_endpoint(hass: HomeAssistant, fake_pad: RunningFakePad) -> None:
    entry = await setup_pad(hass, fake_pad)
    before = dict(entry.data)
    async with TestServer(build_app(FakeSomnusPad()), host=fake_pad.host) as server:
        closed_port = server.port
    result = await reconfigure(hass, entry, closed_port)
    assert result["type"] == "form" and result["errors"]["base"] == "cannot_connect"
    assert dict(entry.data) == before
