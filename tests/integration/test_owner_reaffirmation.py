"""Cold owner reaffirmation keeps stored MAC evidence.

Every discovery runs through Home Assistant's real DHCP watcher and loopback fake pads.
Cold-start tests serialize config entries through Home Assistant's storage backend and
reload them into a fresh HomeAssistant instance with empty in-memory state.
"""

from __future__ import annotations

from typing import Any

from aiohttp.test_utils import TestServer
from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
import pytest
from test_config_flow import _patch_loopback_host_map
from test_contested_address import (
    IP,
    MAC_A,
    MAC_B,
    MAC_C,
    PORT,
    Y,
    Z,
    _add_manual_pad,
    _announce,
    _open_repair,
    _reconfigure,
)
from test_discovery_prefill_and_cards import _ignore_open_card
from test_observed_mac_persistence import W, _fresh_ha_from_storage, _snapshot_config_entries
from test_stale_discovery import _created, _posts, _turn_on

from custom_components.somnus.const import CONF_ADDRESS_SUSPENDED, CONF_OBSERVED_MACS, DOMAIN
from somnus_fake import FakeSomnusPad, build_app
from somnus_fake.pytest_plugin import RunningFakePad

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


@pytest.mark.parametrize("action", ["reconfigure", "enter_address", "retry"])
async def test_cold_reaffirmation_preserves_stored_observed_mac(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """Reaffirming the same address after restart keeps stored MAC evidence."""
    replacement = FakeSomnusPad()
    async with TestServer(build_app(replacement), host=fake_pad.host) as server_b:
        routes: dict[str, int] = {IP: fake_pad.port, Z: fake_pad.port}
        _patch_loopback_host_map(monkeypatch, routes)

        await _announce(hass, dhcp_watcher, IP, MAC_A)
        ignored = await _ignore_open_card(hass, "Previously ignored pad")
        assert ignored.source == SOURCE_IGNORE
        assert ignored.unique_id == MAC_A

        original = _created(dict(await _add_manual_pad(hass, IP)))
        assert original.unique_id is None
        assert original.data[CONF_OBSERVED_MACS] == {IP: MAC_A}

        if action != "reconfigure":
            # A hostname refinement for the ignored pad pauses the MAC-less entry before restart.
            await _announce(hass, dhcp_watcher, IP, MAC_A, hostname="somnuslabsleeppad.local")
            assert original.data[CONF_ADDRESS_SUSPENDED] is True

        saved = await _snapshot_config_entries(hass, hass_storage)
        async with _fresh_ha_from_storage(hass_storage, saved) as (fresh, fresh_watcher):
            fresh_routes: dict[str, int] = {IP: fake_pad.port, Z: fake_pad.port}
            _patch_loopback_host_map(monkeypatch, fresh_routes)

            (entry,) = fresh.config_entries.async_entries(DOMAIN, include_ignore=False)
            assert entry.unique_id is None
            assert entry.data[CONF_OBSERVED_MACS] == {IP: MAC_A}

            await fresh.config_entries.async_setup(entry.entry_id)
            await fresh.async_block_till_done(wait_background_tasks=True)

            if action == "reconfigure":
                result = await _reconfigure(fresh, entry, IP)
                assert (result["type"], result["reason"]) == (
                    FlowResultType.ABORT,
                    "reconfigure_successful",
                )
            else:
                manager, menu = await _open_repair(fresh, entry.entry_id)
                assert menu["menu_options"] == ["enter_address", "remove"]
                form = await manager.async_configure(
                    menu["flow_id"], {"next_step_id": "enter_address"}
                )
                if action == "retry":
                    form = await manager.async_configure(
                        form["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: 1}
                    )
                    assert form["errors"]
                done = await manager.async_configure(
                    form["flow_id"], {CONF_HOST: IP, CONF_PORT: PORT}
                )
                assert done["type"] is FlowResultType.CREATE_ENTRY
                await fresh.async_block_till_done(wait_background_tasks=True)

            assert entry.state is ConfigEntryState.LOADED
            assert entry.unique_id is None

            fresh_routes[IP] = server_b.port
            replacement.requests.clear()
            await _announce(fresh, fresh_watcher, IP, MAC_B)

            assert entry.state is ConfigEntryState.SETUP_RETRY
            assert entry.data[CONF_ADDRESS_SUSPENDED] is True
            assert entry.unique_id is None
            assert entry.data.get(CONF_OBSERVED_MACS) == {IP: MAC_A}
            assert replacement.requests == []
            assert _posts(replacement) == []

            # Owner removes the mistaken entry and old ignore, then adds pad A at Z.
            await fresh.config_entries.async_remove(entry.entry_id)
            (restored_ignored,) = fresh.config_entries.async_entries(DOMAIN)
            assert restored_ignored.unique_id == MAC_A
            await fresh.config_entries.async_remove(restored_ignored.entry_id)
            await fresh.async_block_till_done(wait_background_tasks=True)

            await _announce(fresh, fresh_watcher, Z, MAC_A)
            recovered = _created(dict(await _add_manual_pad(fresh, Z)))
            assert recovered.state is ConfigEntryState.LOADED
            assert recovered.unique_id == MAC_A
            fake_pad.pad.requests.clear()
            await _turn_on(fresh, recovered)
            assert _posts(fake_pad.pad) == ["/api/power"]
            assert replacement.requests == []


async def test_stored_evidence_merge_separation_and_discard(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stored evidence never assigns identity; newer observations replace; leaves discard."""
    replacement = FakeSomnusPad()
    async with TestServer(build_app(replacement), host=fake_pad.host) as server_b:
        routes: dict[str, int] = {
            IP: fake_pad.port,
            Y: fake_pad.port,
            Z: fake_pad.port,
            W: fake_pad.port,
        }
        _patch_loopback_host_map(monkeypatch, routes)

        # Ignore MAC_A at IP and add manual pad at IP so stored comparison evidence is {IP: MAC_A}.
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        await _ignore_open_card(hass, "Ignored A")
        entry_ip = _created(dict(await _add_manual_pad(hass, IP)))
        assert entry_ip.data[CONF_OBSERVED_MACS] == {IP: MAC_A}

        saved = await _snapshot_config_entries(hass, hass_storage)
        async with _fresh_ha_from_storage(hass_storage, saved) as (fresh, fresh_watcher):
            fresh_routes = dict(routes)
            _patch_loopback_host_map(monkeypatch, fresh_routes)

            (restored_ip,) = fresh.config_entries.async_entries(DOMAIN, include_ignore=False)
            (restored_ignored,) = [
                e for e in fresh.config_entries.async_entries(DOMAIN) if e.source == SOURCE_IGNORE
            ]
            await fresh.config_entries.async_setup(restored_ip.entry_id)
            await fresh.async_block_till_done(wait_background_tasks=True)
            assert restored_ip.state is ConfigEntryState.LOADED

            # Remove the old ignore after restart so MAC_A is now unheld, with no fresh DHCP
            # report in this run.
            await fresh.config_entries.async_remove(restored_ignored.entry_id)
            await fresh.async_block_till_done(wait_background_tasks=True)

            # 1. Stored evidence alone NEVER assigns unique_id even when MAC_A is unheld.
            reconfirmed = await _reconfigure(fresh, restored_ip, IP)
            assert reconfirmed["reason"] == "reconfigure_successful"
            assert restored_ip.unique_id is None
            assert restored_ip.data[CONF_OBSERVED_MACS] == {IP: MAC_A}

            # A different occupant still pauses without contacting replacement.
            fresh_routes[IP] = server_b.port
            replacement.requests.clear()
            await _announce(fresh, fresh_watcher, IP, MAC_B)
            assert restored_ip.state is ConfigEntryState.SETUP_RETRY
            assert restored_ip.unique_id is None
            assert replacement.requests == []

            # 2. Rebinding to IP when a newer held MAC_C is observed at IP replaces stored MAC_A.
            fresh_routes[IP] = fake_pad.port
            await _announce(fresh, fresh_watcher, W, MAC_C)
            await _ignore_open_card(fresh, "Ignored C")
            await _announce(fresh, fresh_watcher, IP, MAC_C)
            rebound_c = await _reconfigure(fresh, restored_ip, IP)
            assert rebound_c["reason"] == "reconfigure_successful"
            assert restored_ip.unique_id is None
            assert restored_ip.data[CONF_OBSERVED_MACS] == {IP: MAC_C}

            # 3. Leaving IP for a fresh address W with no current observation at W discards IP.
            # (MAC_C moved from W to IP earlier, so W has no current observation.)
            rebound_w = await _reconfigure(fresh, restored_ip, W)
            assert rebound_w["reason"] == "reconfigure_successful"
            assert restored_ip.unique_id is None
            assert CONF_OBSERVED_MACS not in restored_ip.data
