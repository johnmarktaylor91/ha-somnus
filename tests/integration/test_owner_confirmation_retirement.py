"""Owner confirmation retires contradicting DHCP evidence
and legacy ambiguous_hostname issues are cleared on setup, reconfigure, and removal.

Every discovery runs through Home Assistant's real DHCP watcher and loopback fake pads.
Cold-start tests serialize config entries through Home Assistant's storage backend and
reload them into a fresh HomeAssistant instance with empty in-memory state.
"""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any

from aiohttp.test_utils import TestServer
from homeassistant.config_entries import SOURCE_IGNORE, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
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
    _cards,
    _confirm_card,
    _open_repair,
    _reconfigure,
)
from test_discovery_prefill_and_cards import _ignore_open_card
from test_observed_mac_persistence import W, _fresh_ha_from_storage, _snapshot_config_entries
from test_stale_discovery import _created, _posts, _turn_on

from custom_components.somnus.const import (
    CONF_ADDRESS_SUSPENDED,
    CONF_LAST_SEEN_HOST,
    CONF_OBSERVED_MACS,
    CONF_ZONE_MODE,
    DOMAIN,
)
from custom_components.somnus.observations import (
    current_dhcp_mac,
    current_dhcp_sequence,
    is_current_dhcp_observation,
    record_dhcp_observation,
)
from custom_components.somnus.somnus_local import ZoneMode
from somnus_fake import FakeSomnusPad, build_app
from somnus_fake.pytest_plugin import RunningFakePad

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


def _seed_ambiguous_hostname_issue(hass: HomeAssistant, entry_id: str, title: str) -> str:
    """Create a prior-build persistent ambiguous_hostname issue for entry_id."""
    issue_id = f"ambiguous_hostname_{entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="ambiguous_hostname",
        translation_placeholders={
            "entry": title,
            "host": "bedroom.home.arpa",
            "ip": IP,
            "mac": MAC_A,
        },
    )
    return issue_id


@pytest.mark.parametrize("restart_after_readd", [False, True], ids=["warm", "after_restore"])
async def test_manual_readd_at_owner_verified_ip_does_not_claim_retired_mac(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
    restart_after_readd: bool,
) -> None:
    """Owner confirmation of A at Y retires B's older DHCP observation at Y.

    Deleting and manually re-adding A at Y leaves the entry unidentified instead of
    claiming B's MAC, so a later DHCP announcement of B at Z opens a separate card for B
    and never moves A's controller or sends any read/write to B.
    """
    pad_b = FakeSomnusPad()
    async with TestServer(build_app(pad_b), host=fake_pad.host) as server_b:
        routes: dict[str, int] = {IP: fake_pad.port, Y: server_b.port, Z: server_b.port}
        _patch_loopback_host_map(monkeypatch, routes)

        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        assert len(_cards(hass)) == 1

        # Owner moves A to Y and confirms it in Reconfigure before any DHCP report for A at Y.
        routes[Y] = fake_pad.port
        reconfigured = await _reconfigure(hass, entry_a, Y)
        assert (reconfigured["type"], reconfigured["reason"]) == (
            FlowResultType.ABORT,
            "reconfigure_successful",
        )
        assert entry_a.unique_id == MAC_A
        assert not _cards(hass)
        # Owner input is not treated as a new DHCP announcement for Y.
        assert current_dhcp_mac(hass, (Y, PORT)) is None

        # Owner deletes and manually re-adds A at the same verified IP.
        await hass.config_entries.async_remove(entry_a.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        readded = _created(dict(await _add_manual_pad(hass, Y)))
        assert readded.state is ConfigEntryState.LOADED
        assert readded.unique_id is None
        assert CONF_OBSERVED_MACS not in readded.data

        saved = await _snapshot_config_entries(hass, hass_storage)
        runtime = (
            _fresh_ha_from_storage(hass_storage, saved)
            if restart_after_readd
            else nullcontext((hass, dhcp_watcher))
        )
        async with runtime as (fresh, fw):
            if restart_after_readd:
                _patch_loopback_host_map(monkeypatch, dict(routes))
            restored = fresh.config_entries.async_get_entry(readded.entry_id)
            assert restored is not None
            if restart_after_readd:
                assert await fresh.config_entries.async_setup(restored.entry_id)
                await fresh.async_block_till_done(wait_background_tasks=True)

            # B later announces at Z: A's manual entry stays at Y and B gets its own card.
            await _announce(fresh, fw, Z, MAC_B)
            assert restored.state is ConfigEntryState.LOADED
            assert restored.data[CONF_HOST] == Y
            assert restored.unique_id is None
            assert len(_cards(fresh)) == 1

            # Both a read refresh and a power write reach only pad A, never pad B.
            fake_pad.pad.requests.clear()
            pad_b.requests.clear()
            await restored.runtime_data.async_refresh()
            await _turn_on(fresh, restored)
            assert "/api/state" in [r.path for r in fake_pad.pad.requests]
            assert _posts(fake_pad.pad) == ["/api/power"]
            assert pad_b.requests == []

            # A later fresh DHCP report for A at Y works as usual and identifies the entry.
            await _announce(fresh, fw, Y, MAC_A)
            assert restored.unique_id == MAC_A
            assert restored.data[CONF_HOST] == Y


@pytest.mark.parametrize("cold", [False, True], ids=["warm", "after_restore"])
async def test_repairs_one_tap_retired_after_owner_reconfirms_and_removes_other_entry(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
    cold: bool,
) -> None:
    """Owner reconfirmation of A retires B's last-seen suggestion and open one-tap form."""
    pad_b = FakeSomnusPad()
    async with TestServer(build_app(pad_b), host=fake_pad.host) as server_b:
        routes: dict[str, int] = {IP: fake_pad.port, Y: server_b.port, Z: server_b.port}
        _patch_loopback_host_map(monkeypatch, routes)

        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        entry_b = await _confirm_card(hass)

        saved = await _snapshot_config_entries(hass, hass_storage)
        runtime = (
            _fresh_ha_from_storage(hass_storage, saved)
            if cold
            else nullcontext((hass, dhcp_watcher))
        )
        async with runtime as (fresh, fw):
            if cold:
                _patch_loopback_host_map(monkeypatch, routes)
            a = fresh.config_entries.async_get_entry(entry_a.entry_id)
            b = fresh.config_entries.async_get_entry(entry_b.entry_id)
            assert a is not None
            assert b is not None
            if cold:
                for entry in (a, b):
                    if entry.state is ConfigEntryState.NOT_LOADED:
                        await fresh.config_entries.async_setup(entry.entry_id)
                await fresh.async_block_till_done(wait_background_tasks=True)
                await _announce(fresh, fw, IP, MAC_A)
                await _announce(fresh, fw, Y, MAC_B)

            # B temporarily takes A's IP: HA pauses both and notes B last seen at IP.
            routes[IP] = server_b.port
            await _announce(fresh, fw, IP, MAC_B)
            assert a.data[CONF_ADDRESS_SUSPENDED] is True
            assert b.data[CONF_ADDRESS_SUSPENDED] is True
            assert b.data[CONF_LAST_SEEN_HOST] == IP

            # Open two one-tap Repairs menus for B before A is reconfirmed at IP.
            open_mgr_before, open_menu_before = await _open_repair(fresh, b.entry_id)
            open_mgr_after, open_menu_after = await _open_repair(fresh, b.entry_id)
            assert "use_last_seen" in open_menu_before["menu_options"]
            assert open_menu_before["description_placeholders"]["last_seen_host"] == IP

            # A returns to IP (watcher filters unchanged lease) and owner reconfirms A at IP.
            routes[IP] = fake_pad.port
            await _announce(fresh, fw, IP, MAC_A)
            reconfirmed = await _reconfigure(fresh, a, IP)
            assert (reconfirmed["type"], reconfirmed["reason"]) == (
                FlowResultType.ABORT,
                "reconfigure_successful",
            )
            assert a.state is ConfigEntryState.LOADED
            assert b.data[CONF_ADDRESS_SUSPENDED] is True
            assert CONF_LAST_SEEN_HOST not in b.data

            # Submitting an already-open one-tap form aborts with last_seen_outdated (zero traffic).
            fake_pad.pad.requests.clear()
            pad_b.requests.clear()
            aborted_before = await open_mgr_before.async_configure(
                open_menu_before["flow_id"], {"next_step_id": "use_last_seen"}
            )
            assert (aborted_before["type"], aborted_before["reason"]) == (
                FlowResultType.ABORT,
                "last_seen_outdated",
            )
            assert fake_pad.pad.requests == []
            assert pad_b.requests == []

            # Owner removes A's entry while leaving physical pad A online at IP.
            await fresh.config_entries.async_remove(a.entry_id)
            await fresh.async_block_till_done(wait_background_tasks=True)

            # A newly opened Repairs menu for B no longer offers IP as a one-tap choice.
            _new_mgr, new_menu = await _open_repair(fresh, b.entry_id)
            assert new_menu["menu_options"] == ["enter_address", "remove"]
            assert new_menu["description_placeholders"]["last_seen_host"] == ""

            # Submitting the earlier open one-tap form after A is removed still aborts safely.
            fake_pad.pad.requests.clear()
            pad_b.requests.clear()
            aborted_after = await open_mgr_after.async_configure(
                open_menu_after["flow_id"], {"next_step_id": "use_last_seen"}
            )
            assert (aborted_after["type"], aborted_after["reason"]) == (
                FlowResultType.ABORT,
                "last_seen_outdated",
            )
            assert b.data[CONF_ADDRESS_SUSPENDED] is True
            assert fake_pad.pad.requests == []
            assert pad_b.requests == []

            # A later fresh DHCP report for B at Z restores one-tap recovery to B's own pad.
            await _announce(fresh, fw, Z, MAC_B)
            assert b.data[CONF_LAST_SEEN_HOST] == Z
            fresh_mgr, fresh_menu = await _open_repair(fresh, b.entry_id)
            assert "use_last_seen" in fresh_menu["menu_options"]
            assert fresh_menu["description_placeholders"]["last_seen_host"] == Z
            resumed = await fresh_mgr.async_configure(
                fresh_menu["flow_id"], {"next_step_id": "use_last_seen"}
            )
            await fresh.async_block_till_done(wait_background_tasks=True)
            assert resumed["type"] is FlowResultType.CREATE_ENTRY
            assert b.state is ConfigEntryState.LOADED
            assert b.data[CONF_HOST] == Z

            fake_pad.pad.requests.clear()
            pad_b.requests.clear()
            await b.runtime_data.async_refresh()
            await _turn_on(fresh, b)
            assert "/api/state" in [r.path for r in pad_b.requests]
            assert _posts(pad_b) == ["/api/power"]
            assert fake_pad.pad.requests == []


@pytest.mark.parametrize(
    "flow_kind",
    ["repairs_enter_address", "repairs_one_tap", "discovery_confirm"],
)
async def test_other_known_mac_owner_binds_retire_conflicts_and_preserve_unrelated(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
    flow_kind: str,
) -> None:
    """Repairs enter_address, Repairs one-tap, and discovery confirm share retirement,
    keep unrelated DHCP observations, and preserve unidentified entries' comparison evidence.
    """
    pad_b = FakeSomnusPad()
    pad_c = FakeSomnusPad()
    async with (
        TestServer(build_app(pad_b), host=fake_pad.host) as server_b,
        TestServer(build_app(pad_c), host=fake_pad.host) as server_c,
    ):
        routes: dict[str, int] = {
            IP: fake_pad.port,
            Y: fake_pad.port,
            Z: server_b.port,
            W: server_c.port,
        }
        _patch_loopback_host_map(monkeypatch, routes)

        # Keep an unidentified entry at W with stored comparison evidence for MAC_C.
        await _announce(hass, dhcp_watcher, W, MAC_C)
        ignored_c = await _ignore_open_card(hass, "Ignored C")
        assert ignored_c.source == SOURCE_IGNORE
        unidentified = _created(dict(await _add_manual_pad(hass, W)))
        assert unidentified.unique_id is None
        assert unidentified.data[CONF_OBSERVED_MACS] == {W: MAC_C}

        # Keep an unrelated live DHCP observation at Z for an unconfigured pad.
        unrelated_mac = "cc:ba:97:00:00:0d"
        seq_unrelated = record_dhcp_observation(hass, unrelated_mac, (Z, PORT))

        if flow_kind == "repairs_enter_address":
            await _announce(hass, dhcp_watcher, IP, MAC_A)
            entry_a = await _confirm_card(hass)
            # Pause A with another MAC at IP, and observe B at Y.
            routes[IP] = server_b.port
            await _announce(hass, dhcp_watcher, IP, "cc:ba:97:00:00:0e")
            assert entry_a.data[CONF_ADDRESS_SUSPENDED] is True
            seq_b_at_y = record_dhcp_observation(hass, MAC_B, (Y, PORT))
            # Owner confirms A at Y through Repairs enter_address.
            manager, menu = await _open_repair(hass, entry_a.entry_id)
            form = await manager.async_configure(menu["flow_id"], {"next_step_id": "enter_address"})
            done = await manager.async_configure(form["flow_id"], {CONF_HOST: Y, CONF_PORT: PORT})
            await hass.async_block_till_done(wait_background_tasks=True)
            assert done["type"] is FlowResultType.CREATE_ENTRY
            assert entry_a.unique_id == MAC_A
            assert current_dhcp_mac(hass, (Y, PORT)) is None
            assert not is_current_dhcp_observation(hass, MAC_B, (Y, PORT), seq_b_at_y)
            fake_pad.pad.requests.clear()
            pad_b.requests.clear()
            await entry_a.runtime_data.async_refresh()
            await _turn_on(hass, entry_a)
            assert "/api/state" in [r.path for r in fake_pad.pad.requests]
            assert _posts(fake_pad.pad) == ["/api/power"]
            # A later fresh DHCP report at Y is usable again with a strictly newer sequence.
            fresh_seq = record_dhcp_observation(hass, MAC_B, (Y, PORT))
            assert fresh_seq > seq_b_at_y
            assert current_dhcp_mac(hass, (Y, PORT)) == MAC_B
        elif flow_kind == "repairs_one_tap":
            await _announce(hass, dhcp_watcher, IP, MAC_A)
            entry_a = await _confirm_card(hass)
            await _announce(hass, dhcp_watcher, Z, MAC_B)
            entry_b = await _confirm_card(hass)
            # Pause B with stale last_seen_host=Y, then pause A and observe A at Y.
            routes[Z] = server_c.port
            await _announce(hass, dhcp_watcher, Z, "cc:ba:97:00:00:0e")
            seq_b_at_y = record_dhcp_observation(hass, MAC_B, (Y, PORT))
            hass.config_entries.async_update_entry(
                entry_b, data={**entry_b.data, CONF_LAST_SEEN_HOST: Y}
            )
            routes[IP] = server_b.port
            await _announce(hass, dhcp_watcher, IP, "cc:ba:97:00:00:0f")
            await _announce(hass, dhcp_watcher, Y, MAC_A)
            # Seed stale last_seen_host=Y on entry_b to verify one-tap bind clears it.
            hass.config_entries.async_update_entry(
                entry_b, data={**entry_b.data, CONF_LAST_SEEN_HOST: Y}
            )
            pad_b.requests.clear()
            manager, menu = await _open_repair(hass, entry_a.entry_id)
            done = await manager.async_configure(menu["flow_id"], {"next_step_id": "use_last_seen"})
            await hass.async_block_till_done(wait_background_tasks=True)
            assert done["type"] is FlowResultType.CREATE_ENTRY
            assert entry_a.unique_id == MAC_A
            assert CONF_LAST_SEEN_HOST not in entry_b.data
            assert not is_current_dhcp_observation(hass, MAC_B, (Y, PORT), seq_b_at_y)
            assert current_dhcp_mac(hass, (Y, PORT)) == MAC_A
            await entry_a.runtime_data.async_refresh()
            await _turn_on(hass, entry_a)
        else:
            # Discovery confirmation for MAC_A at Y clears stale conflicting last_seen_host=Y.
            await _announce(hass, dhcp_watcher, Z, MAC_B)
            entry_b = await _confirm_card(hass)
            routes[Z] = server_c.port
            await _announce(hass, dhcp_watcher, Z, "cc:ba:97:00:00:0e")
            seq_b_at_y = record_dhcp_observation(hass, MAC_B, (Y, PORT))
            await _announce(hass, dhcp_watcher, Y, MAC_A)
            hass.config_entries.async_update_entry(
                entry_b, data={**entry_b.data, CONF_LAST_SEEN_HOST: Y}
            )
            pad_b.requests.clear()
            entry_a = await _confirm_card(hass)
            assert entry_a.unique_id == MAC_A
            assert CONF_LAST_SEEN_HOST not in entry_b.data
            assert not is_current_dhcp_observation(hass, MAC_B, (Y, PORT), seq_b_at_y)
            await entry_a.runtime_data.async_refresh()
            await _turn_on(hass, entry_a)

        # Unrelated DHCP observation and unidentified comparison evidence stay intact.
        if flow_kind == "repairs_enter_address":
            assert current_dhcp_sequence(hass, unrelated_mac, (Z, PORT)) == seq_unrelated
        assert unidentified.data[CONF_OBSERVED_MACS] == {W: MAC_C}
        assert pad_b.requests == []


async def test_legacy_ambiguous_hostname_issue_cleared_on_setup_reconfigure_and_remove(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
) -> None:
    """Prior-build persistent ambiguous_hostname issues are deleted on setup,
    on successful reconfigure, and on entry removal.
    """
    registry = ir.async_get(hass)

    # 1. Legacy hostname entry fails setup, deleting the old issue on setup.
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Legacy pad",
        data={CONF_HOST: "bedroom.home.arpa", CONF_PORT: PORT},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    entry.add_to_hass(hass)
    issue_id = _seed_ambiguous_hostname_issue(hass, entry.entry_id, entry.title)
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert registry.async_get_issue(DOMAIN, issue_id) is None

    # 2. Re-seeding the old issue and succeeding in Reconfigure also deletes it.
    _seed_ambiguous_hostname_issue(hass, entry.entry_id, entry.title)
    assert registry.async_get_issue(DOMAIN, issue_id) is not None
    reconfigured = await _reconfigure(hass, entry, fake_pad.host, fake_pad.port)
    assert (reconfigured["type"], reconfigured["reason"]) == (
        FlowResultType.ABORT,
        "reconfigure_successful",
    )
    assert entry.state is ConfigEntryState.LOADED
    assert registry.async_get_issue(DOMAIN, issue_id) is None

    # 3. Removing an entry that was never set up also deletes the old issue.
    unloaded = MockConfigEntry(
        domain=DOMAIN,
        title="Removed legacy pad",
        data={CONF_HOST: "spare.home.arpa", CONF_PORT: PORT},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    unloaded.add_to_hass(hass)
    removed_issue_id = _seed_ambiguous_hostname_issue(hass, unloaded.entry_id, unloaded.title)
    assert registry.async_get_issue(DOMAIN, removed_issue_id) is not None

    await hass.config_entries.async_remove(unloaded.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert registry.async_get_issue(DOMAIN, removed_issue_id) is None
