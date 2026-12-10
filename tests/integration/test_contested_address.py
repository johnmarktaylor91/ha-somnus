"""Pause-only DHCP, owner-confirmed Repairs, and no-replay removal tests.

Every discovery goes through Home Assistant's real DHCP watcher, including its handler
that replays a removed entry's last address. Every HTTP request reaches a loopback fake pad.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from types import MappingProxyType
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.config_entries import (
    SOURCE_IGNORE,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntry,
    ConfigEntryState,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.discovery_flow import DiscoveryKey
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from test_config_flow import _patch_loopback_host_map
from test_stale_discovery import _created, _posts, _turn_on

from custom_components.somnus.const import (
    CONF_ADDRESS_SUSPENDED,
    CONF_LAST_SEEN_HOST,
    CONF_ZONE_MODE,
    DOMAIN,
    ISSUE_ADDRESS_SUSPENDED,
    address_suspended_issue_id,
)
from custom_components.somnus.observations import record_dhcp_observation
from somnus_fake import FakeSomnusPad, build_app
from somnus_fake.pytest_plugin import RunningFakePad

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

IP, Y, Z = "192.0.2.80", "192.0.2.81", "192.0.2.82"
MAC_A, MAC_B, MAC_C = "cc:ba:97:00:00:0a", "cc:ba:97:00:00:0b", "cc:ba:97:00:00:0c"
PORT = 8080


async def _announce(
    hass: HomeAssistant,
    watcher: Any,
    ip: str,
    mac: str,
    hostname: str = "somnuslabsleeppad",
) -> None:
    """Report a pad to Home Assistant's real DHCP watcher."""
    watcher.async_process_client(ip, hostname, mac.replace(":", ""))
    await hass.async_block_till_done(wait_background_tasks=True)


def _cards(hass: HomeAssistant) -> list[dict[str, Any]]:
    return [dict(card) for card in hass.config_entries.flow.async_progress_by_handler(DOMAIN)]


async def _confirm_card(hass: HomeAssistant) -> ConfigEntry:
    """Confirm the one open discovery card and return the new entry."""
    (card,) = _cards(hass)
    result = await hass.config_entries.flow.async_configure(
        card["flow_id"], {CONF_ZONE_MODE: "single"}
    )
    await hass.async_block_till_done()
    return _created(dict(result))


async def _add_manual_pad(hass: HomeAssistant, host: str, port: int = PORT) -> Any:
    form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {CONF_HOST: host, CONF_PORT: port, CONF_ZONE_MODE: "single"}
    )
    await hass.async_block_till_done()
    return result


async def _reconfigure(
    hass: HomeAssistant, entry: ConfigEntry, host: str, port: int = PORT
) -> dict[str, Any]:
    flows = hass.config_entries.flow
    form = await flows.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await flows.async_configure(form["flow_id"], {CONF_HOST: host, CONF_PORT: port})
    await hass.async_block_till_done(wait_background_tasks=True)
    return dict(result)


async def _open_repair(hass: HomeAssistant, entry_id: str) -> tuple[Any, dict[str, Any]]:
    assert await async_setup_component(hass, "repairs", {})
    manager = repairs_flow_manager(hass)
    assert manager is not None
    issue_id = address_suspended_issue_id(entry_id)
    flow = await manager.async_init(DOMAIN, data={"issue_id": issue_id})
    return manager, dict(flow)


async def test_hostname_refinement_does_not_unpause_entry(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An FQDN hostname refinement never unpauses A, so B never receives A's commands."""
    other = FakeSomnusPad()
    async with TestServer(build_app(other), host=fake_pad.host) as server_b:
        _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port})
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)
        assert "dhcp" not in entry_a.discovery_keys

        # Pad B appears at IP: A is paused and no card is offered for B at occupied IP.
        _patch_loopback_host_map(monkeypatch, {IP: server_b.port})
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        assert entry_a.data[CONF_ADDRESS_SUSPENDED] is True
        assert entry_a.state is ConfigEntryState.SETUP_RETRY
        assert _cards(hass) == []

        # A returns with an FQDN hostname spelling (HA delivers it): A must stay paused.
        _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port})
        await _announce(hass, dhcp_watcher, IP, MAC_A, hostname="somnuslabsleeppad.local")
        assert entry_a.data[CONF_ADDRESS_SUSPENDED] is True
        assert entry_a.state is ConfigEntryState.SETUP_RETRY

        # B returns with its unchanged short hostname (HA filters it): turn_on(A) hits neither.
        _patch_loopback_host_map(monkeypatch, {IP: server_b.port})
        fake_pad.pad.requests.clear()
        other.requests.clear()
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        with contextlib.suppress(HomeAssistantError):
            await _turn_on(hass, entry_a)
        await hass.async_block_till_done()
        assert _posts(other) == []
        assert _posts(fake_pad.pad) == []

        # Owner gives A its own address Z and resumes it via Repairs "enter_address".
        _patch_loopback_host_map(monkeypatch, {IP: server_b.port, Z: fake_pad.port})
        manager, menu = await _open_repair(hass, entry_a.entry_id)
        assert menu["menu_options"] == ["enter_address", "remove"]
        form = await manager.async_configure(menu["flow_id"], {"next_step_id": "enter_address"})
        done = await manager.async_configure(form["flow_id"], {CONF_HOST: Z, CONF_PORT: PORT})
        await hass.async_block_till_done()
        assert done["type"] is FlowResultType.CREATE_ENTRY
        assert entry_a.state is ConfigEntryState.LOADED
        assert entry_a.data[CONF_HOST] == Z
        await _turn_on(hass, entry_a)
        assert _posts(fake_pad.pad) == ["/api/power"]
        assert _posts(other) == []


async def test_removing_paused_entry_preserves_newer_discovery_card(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removing paused A never replaces B's newer discovery card at Y with stale IP."""
    other = FakeSomnusPad()
    async with TestServer(build_app(other), host=fake_pad.host) as server_b:
        _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port})
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)

        _patch_loopback_host_map(monkeypatch, {IP: server_b.port})
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        assert entry_a.data[CONF_ADDRESS_SUSPENDED] is True
        assert _cards(hass) == []

        # A returns to IP (filtered by HA) and B announces at free Y: B gets a card at Y.
        _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port, Y: server_b.port})
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        (card,) = _cards(hass)
        assert card["context"]["title_placeholders"]["host"] == Y

        # Removing A replays nothing and leaves B's card at Y untouched.
        await hass.config_entries.async_remove(entry_a.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        (remaining_card,) = _cards(hass)
        assert remaining_card["flow_id"] == card["flow_id"]
        assert remaining_card["context"]["title_placeholders"]["host"] == Y

        fake_pad.pad.requests.clear()
        other.requests.clear()
        entry_b = await _confirm_card(hass)
        await _turn_on(hass, entry_b)
        assert entry_b.data[CONF_HOST] == Y
        assert entry_b.state is ConfigEntryState.LOADED
        assert _posts(fake_pad.pad) == []
        assert _posts(other) == ["/api/power"]


async def test_removing_owner_moved_entry_preserves_other_pad(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deleting an owner-moved entry replays no stale DHCP address onto the other pad."""
    other = FakeSomnusPad()
    async with TestServer(build_app(other), host=fake_pad.host) as server_b:
        _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port, Y: server_b.port})
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        entry_b = await _confirm_card(hass)

        # B takes IP: both A and B are paused; B records IP as its last-seen address.
        _patch_loopback_host_map(monkeypatch, {IP: server_b.port, Z: fake_pad.port})
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        assert entry_a.state is ConfigEntryState.SETUP_RETRY
        assert entry_b.state is ConfigEntryState.SETUP_RETRY

        # Owner moves A to Z via Reconfigure and confirms B at IP in one Repairs tap.
        moved_a = await _reconfigure(hass, entry_a, Z)
        assert moved_a["reason"] == "reconfigure_successful"
        assert entry_a.state is ConfigEntryState.LOADED
        assert entry_b.state is ConfigEntryState.SETUP_RETRY

        manager, menu = await _open_repair(hass, entry_b.entry_id)
        assert menu["menu_options"] == ["use_last_seen", "enter_address", "remove"]
        assert menu["description_placeholders"]["last_seen_host"] == IP
        done = await manager.async_configure(menu["flow_id"], {"next_step_id": "use_last_seen"})
        await hass.async_block_till_done(wait_background_tasks=True)
        assert done["type"] is FlowResultType.CREATE_ENTRY
        assert entry_b.state is ConfigEntryState.LOADED
        assert entry_b.data[CONF_HOST] == IP

        # Deleting A in Settings must never replay IP or disturb loaded B.
        fake_pad.pad.requests.clear()
        other.requests.clear()
        await hass.config_entries.async_remove(entry_a.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry_b.state is ConfigEntryState.LOADED
        assert _cards(hass) == []
        await _turn_on(hass, entry_b)
        assert _posts(other) == ["/api/power"]
        assert _posts(fake_pad.pad) == []


async def test_owner_can_reaffirm_original_reservation_without_new_dhcp(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After B moves to Z, the owner reaffirms A at IP even with no new DHCP for A."""
    other = FakeSomnusPad()
    async with TestServer(build_app(other), host=fake_pad.host) as server_b:
        _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port, Y: server_b.port})
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        entry_b = await _confirm_card(hass)

        # B claims IP: both paused.
        _patch_loopback_host_map(monkeypatch, {IP: server_b.port})
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        assert entry_a.state is ConfigEntryState.SETUP_RETRY
        assert entry_b.state is ConfigEntryState.SETUP_RETRY

        # Owner reserves Z for B and keeps IP for A; HA sees B at Z and filters A at IP.
        _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port, Z: server_b.port})
        await _announce(hass, dhcp_watcher, Z, MAC_B)
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        assert entry_b.state is ConfigEntryState.SETUP_RETRY
        assert entry_b.data[CONF_LAST_SEEN_HOST] == Z
        assert entry_a.state is ConfigEntryState.SETUP_RETRY

        # Owner moves B to Z and reaffirms A at IP via Reconfigure.
        res_b = await _reconfigure(hass, entry_b, Z)
        assert res_b["reason"] == "reconfigure_successful"
        res_a = await _reconfigure(hass, entry_a, IP)
        assert res_a["reason"] == "reconfigure_successful"

        assert entry_a.state is ConfigEntryState.LOADED
        assert entry_a.data[CONF_HOST] == IP
        assert entry_b.state is ConfigEntryState.LOADED
        assert entry_b.data[CONF_HOST] == Z

        fake_pad.pad.requests.clear()
        other.requests.clear()
        await _turn_on(hass, entry_a)
        assert _posts(fake_pad.pad) == ["/api/power"]
        assert _posts(other) == []
        await _turn_on(hass, entry_b)
        assert _posts(other) == ["/api/power"]


async def test_single_unpaused_pad_moves_to_free_address(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unpaused pad follows free addresses and keeps no DHCP key."""
    _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port, Y: fake_pad.port})
    created = await _add_manual_pad(hass, IP)
    entry = _created(dict(created))
    for address in (IP, Y, IP):
        await _announce(hass, dhcp_watcher, address, MAC_A)
        assert entry.data[CONF_HOST] == address
        assert entry.unique_id == MAC_A
        assert entry.state is ConfigEntryState.LOADED
        assert "dhcp" not in entry.discovery_keys

    # Removing the entry replays nothing; pad can be re-added by address or a new DHCP change.
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _cards(hass) == []
    await _announce(hass, dhcp_watcher, Y, MAC_A)
    (card,) = _cards(hass)
    assert card["context"]["unique_id"] == MAC_A
    replacement = await _confirm_card(hass)
    assert replacement.data[CONF_HOST] == Y
    assert replacement.state is ConfigEntryState.LOADED


async def test_paused_pad_seen_at_free_address_resumes_with_one_repairs_tap(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A paused pad seen at a free address stays paused until one Repairs tap."""
    other = FakeSomnusPad()
    async with TestServer(build_app(other), host=fake_pad.host) as server_b:
        _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port})
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)

        # Conflict at IP pauses A.
        _patch_loopback_host_map(monkeypatch, {IP: server_b.port, Z: fake_pad.port})
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        assert entry_a.data[CONF_ADDRESS_SUSPENDED] is True
        assert entry_a.state is ConfigEntryState.SETUP_RETRY

        # Pad A is later seen at free address Z: stays paused, no polls or writes!
        fake_pad.pad.requests.clear()
        other.requests.clear()
        await _announce(hass, dhcp_watcher, Z, MAC_A)
        assert entry_a.data[CONF_ADDRESS_SUSPENDED] is True
        assert entry_a.data[CONF_HOST] == IP
        assert entry_a.data[CONF_LAST_SEEN_HOST] == Z
        assert entry_a.state is ConfigEntryState.SETUP_RETRY
        assert fake_pad.pad.requests == []
        assert other.requests == []

        # One Repairs tap resumes A at Z.
        manager, menu = await _open_repair(hass, entry_a.entry_id)
        assert menu["menu_options"] == ["use_last_seen", "enter_address", "remove"]
        assert menu["description_placeholders"]["last_seen_host"] == Z
        done = await manager.async_configure(menu["flow_id"], {"next_step_id": "use_last_seen"})
        await hass.async_block_till_done()
        assert done["type"] is FlowResultType.CREATE_ENTRY
        assert entry_a.state is ConfigEntryState.LOADED
        assert entry_a.data == {CONF_HOST: Z, CONF_PORT: PORT}
        assert (
            ir.async_get(hass).async_get_issue(DOMAIN, address_suspended_issue_id(entry_a.entry_id))
            is None
        )


async def test_replacement_pad_at_old_address_after_repairs_remove(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replacement pauses old entry, 'gone' removes it cleanly, then new pad is added."""
    replacement = FakeSomnusPad()
    async with TestServer(build_app(replacement), host=fake_pad.host) as server_new:
        _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port})
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        old_entry = await _confirm_card(hass)

        # Replacement pad takes IP: old entry paused, zero requests to replacement, no card.
        _patch_loopback_host_map(monkeypatch, {IP: server_new.port})
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        assert old_entry.data[CONF_ADDRESS_SUSPENDED] is True
        assert old_entry.state is ConfigEntryState.SETUP_RETRY
        assert _cards(hass) == []
        assert replacement.requests == []

        # Manual add at IP is rejected while old entry is still bound there.
        refused = await _add_manual_pad(hass, IP)
        assert (refused["type"], refused["reason"]) == (FlowResultType.ABORT, "already_configured")

        # Owner picks "This pad is gone: remove it" in Repairs.
        manager, menu = await _open_repair(hass, old_entry.entry_id)
        assert menu["menu_options"] == ["enter_address", "remove"]
        removed = await manager.async_configure(menu["flow_id"], {"next_step_id": "remove"})
        await hass.async_block_till_done(wait_background_tasks=True)
        assert removed["type"] is FlowResultType.CREATE_ENTRY
        assert hass.config_entries.async_entries(DOMAIN) == []
        assert _cards(hass) == []

        # Owner adds the replacement pad by address and controls it cleanly.
        added = await _add_manual_pad(hass, IP)
        new_entry = _created(dict(added))
        assert new_entry.state is ConfigEntryState.LOADED
        assert new_entry.data[CONF_HOST] == IP
        await _turn_on(hass, new_entry)
        assert _posts(replacement) == ["/api/power"]
        assert _posts(fake_pad.pad) == []


async def test_swapped_pads_both_paused_and_resumed_by_owner(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two pads that swap leases are both paused, then resumed one tap each."""
    pad_b = FakeSomnusPad()
    async with TestServer(build_app(pad_b), host=fake_pad.host) as server_b:
        _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port, Y: server_b.port})
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        entry_b = await _confirm_card(hass)

        # Pads swap: A is now at Y, B is now at IP.
        _patch_loopback_host_map(monkeypatch, {IP: server_b.port, Y: fake_pad.port})
        fake_pad.pad.requests.clear()
        pad_b.requests.clear()
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        await _announce(hass, dhcp_watcher, Y, MAC_A)

        assert entry_a.state is ConfigEntryState.SETUP_RETRY
        assert entry_b.state is ConfigEntryState.SETUP_RETRY
        assert entry_a.data[CONF_LAST_SEEN_HOST] == Y
        assert entry_b.data[CONF_LAST_SEEN_HOST] == IP

        # Neither entry sends writes while paused.
        for entry in (entry_a, entry_b):
            with contextlib.suppress(HomeAssistantError):
                await _turn_on(hass, entry)
        assert _posts(fake_pad.pad) == []
        assert _posts(pad_b) == []

        # Owner resumes A at Y in one Repairs tap (unbinding paused B's stale Y).
        manager, menu_a = await _open_repair(hass, entry_a.entry_id)
        assert menu_a["menu_options"] == ["use_last_seen", "enter_address", "remove"]
        done_a = await manager.async_configure(menu_a["flow_id"], {"next_step_id": "use_last_seen"})
        await hass.async_block_till_done()
        assert done_a["type"] is FlowResultType.CREATE_ENTRY
        assert entry_a.state is ConfigEntryState.LOADED
        assert entry_a.data[CONF_HOST] == Y
        assert CONF_HOST not in entry_b.data
        assert entry_b.data[CONF_ADDRESS_SUSPENDED] is True

        # Attempting to bind B to Y while A is active there is rejected.
        rejected = await _reconfigure(hass, entry_b, Y)
        assert (rejected["type"], rejected["reason"]) == (
            FlowResultType.ABORT,
            "already_configured",
        )

        # Owner resumes B at IP in one Repairs tap.
        manager, menu_b = await _open_repair(hass, entry_b.entry_id)
        assert menu_b["menu_options"] == ["use_last_seen", "enter_address", "remove"]
        assert menu_b["description_placeholders"]["last_seen_host"] == IP
        done_b = await manager.async_configure(menu_b["flow_id"], {"next_step_id": "use_last_seen"})
        await hass.async_block_till_done()
        assert done_b["type"] is FlowResultType.CREATE_ENTRY
        assert entry_b.state is ConfigEntryState.LOADED
        assert entry_b.data[CONF_HOST] == IP

        # Each entry now controls its own pad only.
        fake_pad.pad.requests.clear()
        pad_b.requests.clear()
        await _turn_on(hass, entry_a)
        assert _posts(fake_pad.pad) == ["/api/power"]
        assert _posts(pad_b) == []
        await _turn_on(hass, entry_b)
        assert _posts(pad_b) == ["/api/power"]


async def test_existing_dhcp_key_dropped_on_setup_and_pause_survives_restart(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cold boot: setup drops any pre-existing DHCP key and recreates paused Repairs."""
    _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port})
    legacy_key = DiscoveryKey(domain="dhcp", key=MAC_A.replace(":", ""), version=1)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Legacy Pad",
        unique_id=MAC_A,
        data={CONF_HOST: IP, CONF_PORT: PORT},
        options={CONF_ZONE_MODE: "single"},
        discovery_keys=MappingProxyType({"dhcp": (legacy_key,)}),
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert "dhcp" not in entry.discovery_keys

    # Pause persists across cold setup without probing the pad and recreates the Repairs issue.
    paused = MockConfigEntry(
        domain=DOMAIN,
        title="Paused Pad",
        unique_id=MAC_B,
        data={CONF_HOST: Y, CONF_PORT: PORT, CONF_ADDRESS_SUSPENDED: True},
        options={CONF_ZONE_MODE: "single"},
        discovery_keys=MappingProxyType(
            {"dhcp": (DiscoveryKey(domain="dhcp", key=MAC_B.replace(":", ""), version=1),)}
        ),
    )
    paused.add_to_hass(hass)
    fake_pad.pad.requests.clear()
    assert not await hass.config_entries.async_setup(paused.entry_id)
    assert paused.state is ConfigEntryState.SETUP_RETRY
    assert "dhcp" not in paused.discovery_keys
    assert fake_pad.pad.requests == []
    issue = ir.async_get(hass).async_get_issue(DOMAIN, address_suspended_issue_id(paused.entry_id))
    assert issue is not None and issue.is_fixable is True


async def test_repairs_flow_validation_conflicts_and_stale_entries(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repairs flow validates addresses, rejects active conflicts, and handles removed entries."""
    other = FakeSomnusPad()

    async def _bad_state(_req: web.Request) -> web.Response:
        return web.Response(status=500)

    bad_app = web.Application()
    bad_app.router.add_get("/api/state", _bad_state)
    async with (
        TestServer(build_app(other), host=fake_pad.host) as server_b,
        TestServer(bad_app, host=fake_pad.host) as bad_server,
    ):
        _patch_loopback_host_map(
            monkeypatch,
            {IP: fake_pad.port, Y: server_b.port, Z: bad_server.port},
        )
        active = MockConfigEntry(
            domain=DOMAIN,
            title="Active Pad",
            unique_id=MAC_A,
            data={CONF_HOST: IP, CONF_PORT: PORT},
            options={CONF_ZONE_MODE: "single"},
        )
        paused = MockConfigEntry(
            domain=DOMAIN,
            title="Paused Pad",
            unique_id=MAC_B,
            data={
                CONF_HOST: "192.0.2.90",
                CONF_PORT: PORT,
                CONF_ADDRESS_SUSPENDED: True,
                CONF_LAST_SEEN_HOST: IP,
            },
            options={CONF_ZONE_MODE: "single"},
        )
        active.add_to_hass(hass)
        paused.add_to_hass(hass)
        assert await hass.config_entries.async_setup(active.entry_id)
        await hass.async_block_till_done()
        assert paused.state is ConfigEntryState.SETUP_RETRY

        # 0. A stored last_seen_host without a live DHCP observation (e.g. after restart)
        # is not offered as a one-tap suggestion; enter_address and remove stay available.
        manager, cold_menu = await _open_repair(hass, paused.entry_id)
        assert cold_menu["menu_options"] == ["enter_address", "remove"]

        # 1. use_last_seen pointing at active entry's address rejects with already_configured.
        record_dhcp_observation(hass, MAC_B, (IP, PORT))
        manager, menu = await _open_repair(hass, paused.entry_id)
        conflict = await manager.async_configure(menu["flow_id"], {"next_step_id": "use_last_seen"})
        assert (conflict["type"], conflict["reason"]) == (
            FlowResultType.ABORT,
            "already_configured",
        )

        # 2. use_last_seen failing probe falls back to enter_address form with error.
        hass.config_entries.async_update_entry(paused, data={**paused.data, CONF_LAST_SEEN_HOST: Z})
        record_dhcp_observation(hass, MAC_B, (Z, PORT))
        manager, menu = await _open_repair(hass, paused.entry_id)
        fallback = await manager.async_configure(menu["flow_id"], {"next_step_id": "use_last_seen"})
        assert fallback["type"] is FlowResultType.FORM
        assert fallback["step_id"] == "enter_address"
        assert fallback["errors"]["base"] == "not_somnus"

        # 3. enter_address validates invalid host and rejects active conflict.
        bad_host = await manager.async_configure(
            fallback["flow_id"], {CONF_HOST: "http://bad/path", CONF_PORT: PORT}
        )
        assert bad_host["type"] is FlowResultType.FORM
        assert bad_host["errors"][CONF_HOST] == "invalid_ip"

        bad_probe = await manager.async_configure(
            fallback["flow_id"], {CONF_HOST: Z, CONF_PORT: PORT}
        )
        assert bad_probe["type"] is FlowResultType.FORM
        assert bad_probe["errors"]["base"] == "not_somnus"

        dup = await manager.async_configure(fallback["flow_id"], {CONF_HOST: IP, CONF_PORT: PORT})
        assert (dup["type"], dup["reason"]) == (FlowResultType.ABORT, "already_configured")

        # 4. use_last_seen when last_seen disappeared mid-flow aborts with last_seen_outdated.
        manager, menu = await _open_repair(hass, paused.entry_id)
        hass.config_entries.async_update_entry(
            paused, data={k: v for k, v in paused.data.items() if k != CONF_LAST_SEEN_HOST}
        )
        aborted = await manager.async_configure(menu["flow_id"], {"next_step_id": "use_last_seen"})
        assert (aborted["type"], aborted["reason"]) == (
            FlowResultType.ABORT,
            "last_seen_outdated",
        )
        assert paused.data[CONF_ADDRESS_SUSPENDED] is True

        # 5. Stale Repairs flows whose entry was deleted mid-flow close cleanly.
        for step_id in ("use_last_seen", "enter_address", "remove"):
            temp = MockConfigEntry(
                domain=DOMAIN,
                title="Temp Pad",
                unique_id=MAC_C,
                data={
                    CONF_HOST: Y,
                    CONF_PORT: PORT,
                    CONF_ADDRESS_SUSPENDED: True,
                    CONF_LAST_SEEN_HOST: Z,
                },
                options={CONF_ZONE_MODE: "single"},
            )
            temp.add_to_hass(hass)
            assert not await hass.config_entries.async_setup(temp.entry_id)
            record_dhcp_observation(hass, MAC_C, (Z, PORT))
            manager, menu = await _open_repair(hass, temp.entry_id)
            await hass.config_entries.async_remove(temp.entry_id)
            closed = await manager.async_configure(menu["flow_id"], {"next_step_id": step_id})
            assert closed["type"] is FlowResultType.CREATE_ENTRY

        # Opening a Repairs flow for a nonexistent entry_id also closes cleanly.
        ir.async_create_issue(
            hass,
            DOMAIN,
            address_suspended_issue_id("missing"),
            is_fixable=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_ADDRESS_SUSPENDED,
            translation_placeholders={"entry": "Gone"},
            data={"entry_id": "missing"},
        )
        _, missing_flow = await _open_repair(hass, "missing")
        assert missing_flow["type"] is FlowResultType.CREATE_ENTRY


def test_paused_issue_and_r9_5_translations_format_in_all_locales() -> None:
    """Every Repairs string formats cleanly in en, de, sv with IP-only wording."""
    comp_dir = Path(__file__).resolve().parents[2] / "custom_components" / "somnus"
    for rel in (
        "strings.json",
        "translations/en.json",
        "translations/de.json",
        "translations/sv.json",
    ):
        payload = json.loads((comp_dir / rel).read_text(encoding="utf-8"))
        issue = payload["issues"][ISSUE_ADDRESS_SUSPENDED]
        assert "Pad A" in issue["title"].format(entry="Pad A")
        init = issue["fix_flow"]["step"]["init"]
        assert "Pad A" in init["title"].format(entry="Pad A")
        assert "Pad A" in init["description"].format(entry="Pad A")
        assert Y in init["menu_options"]["use_last_seen"].format(last_seen_host=Y)
        enter = issue["fix_flow"]["step"]["enter_address"]
        assert "Pad A" in enter["title"].format(entry="Pad A")
        assert "Pad A" in enter["description"].format(entry="Pad A")
        assert issue["fix_flow"]["error"]["invalid_ip"]
        assert payload["config"]["error"]["invalid_ip"]
        assert payload["exceptions"]["invalid_ip_address"]["message"]
        assert issue["fix_flow"]["abort"]["already_configured"]
        assert issue["fix_flow"]["abort"]["last_seen_outdated"]
        multi_desc = payload["issues"]["multiple_pads_need_fixed_addresses"]["description"].lower()
        assert "dhcp" in multi_desc
        assert not any(word in multi_desc for word in ("hostname", "värdnamn"))


async def test_repairs_clears_last_seen_after_another_pad_claims_address(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another pad claiming Y clears A's stored suggestion so Repairs cannot bind A to B."""
    other = FakeSomnusPad()
    async with TestServer(build_app(other), host=fake_pad.host) as server_b:
        _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port})
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)

        _patch_loopback_host_map(monkeypatch, {IP: server_b.port, Y: fake_pad.port})
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        await _announce(hass, dhcp_watcher, Y, MAC_A)
        assert entry_a.data[CONF_LAST_SEEN_HOST] == Y

        # A is offline; B's lease moves from IP to Y.
        _patch_loopback_host_map(monkeypatch, {Y: server_b.port})
        other.requests.clear()
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        (card,) = _cards(hass)
        assert card["context"]["unique_id"] == MAC_B
        assert card["context"]["title_placeholders"]["host"] == Y
        assert CONF_LAST_SEEN_HOST not in entry_a.data

        # Repairs must not recommend Y now that B holds Y; typing an address remains available.
        other.requests.clear()
        manager, menu = await _open_repair(hass, entry_a.entry_id)
        assert menu["menu_options"] == ["enter_address", "remove"]
        assert menu["description_placeholders"]["last_seen_host"] == ""
        with contextlib.suppress(HomeAssistantError):
            await _turn_on(hass, entry_a)
        assert other.requests == []

        # Owner can still resume A manually at its own address Z without touching B.
        _patch_loopback_host_map(monkeypatch, {Y: server_b.port, Z: fake_pad.port})
        form = await manager.async_configure(menu["flow_id"], {"next_step_id": "enter_address"})
        done = await manager.async_configure(form["flow_id"], {CONF_HOST: Z, CONF_PORT: PORT})
        await hass.async_block_till_done(wait_background_tasks=True)
        assert done["type"] is FlowResultType.CREATE_ENTRY
        assert entry_a.state is ConfigEntryState.LOADED
        assert entry_a.data[CONF_HOST] == Z
        fake_pad.pad.requests.clear()
        other.requests.clear()
        await _turn_on(hass, entry_a)
        assert _posts(fake_pad.pad) == ["/api/power"]
        assert _posts(other) == []


async def test_ignored_pad_at_configured_address_pauses_entry(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ignored pad taking A's address pauses A and keeps B's discovery card suppressed."""
    other = FakeSomnusPad()
    async with TestServer(build_app(other), host=fake_pad.host) as server_b:
        _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port, Y: server_b.port})
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)

        await _announce(hass, dhcp_watcher, Y, MAC_B)
        (card,) = _cards(hass)
        ctx = card["context"]
        ignored = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_IGNORE, "discovery_key": ctx["discovery_key"]},
            data={"unique_id": ctx["unique_id"], "title": "Second pad"},
        )
        assert ignored["result"].source == SOURCE_IGNORE
        assert _cards(hass) == []

        # Ignored B takes A's configured address IP: A must pause and B must not get a card.
        _patch_loopback_host_map(monkeypatch, {IP: server_b.port})
        fake_pad.pad.requests.clear()
        other.requests.clear()
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        assert entry_a.data[CONF_ADDRESS_SUSPENDED] is True
        assert entry_a.state is ConfigEntryState.SETUP_RETRY
        assert _cards(hass) == []
        issue_reg = ir.async_get(hass)
        assert issue_reg.async_get_issue(DOMAIN, address_suspended_issue_id(entry_a.entry_id))
        ignored_issue = issue_reg.async_get_issue(
            DOMAIN, address_suspended_issue_id(ignored["result"].entry_id)
        )
        assert ignored_issue is None

        with contextlib.suppress(HomeAssistantError):
            await _turn_on(hass, entry_a)
        await hass.async_block_till_done()
        assert other.requests == []
        assert _posts(fake_pad.pad) == []

        # Ignored B also invalidates any paused entry's stored last_seen_host when B claims it.
        _patch_loopback_host_map(monkeypatch, {Z: fake_pad.port})
        await _announce(hass, dhcp_watcher, Z, MAC_A)
        assert entry_a.data[CONF_LAST_SEEN_HOST] == Z
        _patch_loopback_host_map(monkeypatch, {Z: server_b.port})
        await _announce(hass, dhcp_watcher, Z, MAC_B)
        assert CONF_LAST_SEEN_HOST not in entry_a.data
        assert _cards(hass) == []


async def test_open_repairs_suggestion_aborts_on_race_or_move(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pinned Repairs suggestion aborts if superseded before click or during validation."""
    other = FakeSomnusPad()
    race_trigger = False

    @web.middleware
    async def _race_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
        nonlocal race_trigger
        if race_trigger and request.path == "/api/state":
            race_trigger = False
            dhcp_watcher.async_process_client(Y, "somnuslabsleeppad", MAC_B.replace(":", ""))
            await asyncio.sleep(0)
        return await handler(request)

    racing_app = build_app(other)
    racing_app.middlewares.append(_race_middleware)
    async with TestServer(racing_app, host=fake_pad.host) as server_b:
        _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port})
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)

        # Conflict pauses A, then A is seen at Y.
        _patch_loopback_host_map(monkeypatch, {IP: server_b.port, Y: fake_pad.port})
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        await _announce(hass, dhcp_watcher, Y, MAC_A)

        # 1. Owner opens Repairs offering Y; before clicking, A moves to Z.
        # The pinned Y suggestion aborts instead of silently binding to Z.
        manager, menu_stale_move = await _open_repair(hass, entry_a.entry_id)
        assert menu_stale_move["description_placeholders"]["last_seen_host"] == Y
        _patch_loopback_host_map(
            monkeypatch, {IP: server_b.port, Y: server_b.port, Z: fake_pad.port}
        )
        await _announce(hass, dhcp_watcher, Z, MAC_A)
        assert entry_a.data[CONF_LAST_SEEN_HOST] == Z
        other.requests.clear()
        moved_abort = await manager.async_configure(
            menu_stale_move["flow_id"], {"next_step_id": "use_last_seen"}
        )
        assert (moved_abort["type"], moved_abort["reason"]) == (
            FlowResultType.ABORT,
            "last_seen_outdated",
        )
        assert entry_a.state is ConfigEntryState.SETUP_RETRY
        assert entry_a.data[CONF_ADDRESS_SUSPENDED] is True
        assert other.requests == []

        # 2. A returns to Y, owner opens Repairs offering Y, then B claims Y mid-validation.
        # Recheck under the endpoint lock after validation aborts and keeps A paused.
        _patch_loopback_host_map(monkeypatch, {IP: server_b.port, Y: server_b.port})
        await _announce(hass, dhcp_watcher, Y, MAC_A)
        manager, menu_race = await _open_repair(hass, entry_a.entry_id)
        assert menu_race["description_placeholders"]["last_seen_host"] == Y
        other.requests.clear()
        race_trigger = True
        raced_abort = await manager.async_configure(
            menu_race["flow_id"], {"next_step_id": "use_last_seen"}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        assert (raced_abort["type"], raced_abort["reason"]) == (
            FlowResultType.ABORT,
            "last_seen_outdated",
        )
        assert entry_a.state is ConfigEntryState.SETUP_RETRY
        assert entry_a.data[CONF_ADDRESS_SUSPENDED] is True
        assert CONF_LAST_SEEN_HOST not in entry_a.data
        with contextlib.suppress(HomeAssistantError):
            await _turn_on(hass, entry_a)
        assert _posts(other) == []

        # 3. Paused A seen back at its own bound host IP (FQDN) clears any prior suggestion.
        _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port, Z: fake_pad.port})
        await _announce(hass, dhcp_watcher, Z, MAC_A)
        assert entry_a.data[CONF_LAST_SEEN_HOST] == Z
        await _announce(hass, dhcp_watcher, IP, MAC_A, hostname="somnuslabsleeppad.local")
        assert CONF_LAST_SEEN_HOST not in entry_a.data
