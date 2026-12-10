"""IP-only addresses eliminate DNS failures.

Every discovery runs through Home Assistant's real DHCP watcher and loopback fake pads.
Cold-start tests serialize config entries through Home Assistant's storage backend and
reload them into a fresh HomeAssistant instance with empty in-memory state.
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext, suppress
import json
from pathlib import Path
import socket
from typing import Any

from aiohttp.test_utils import TestServer
from homeassistant.config_entries import (
    SOURCE_IGNORE,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryState,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from test_config_flow import _patch_loopback_host_map
from test_contested_address import (
    IP,
    MAC_A,
    MAC_B,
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
from test_observed_mac_persistence import _fresh_ha_from_storage, _snapshot_config_entries
from test_owner_bind_identity import _schema_defaults
from test_stale_discovery import _created, _posts, _turn_on

from custom_components.somnus import async_release_endpoint_reservation, async_reserve_endpoint
from custom_components.somnus.const import (
    CONF_ADDRESS_SUSPENDED,
    CONF_LAST_SEEN_HOST,
    CONF_ZONE_MODE,
    DOMAIN,
    parse_ip_address,
    parse_ip_endpoint,
)
from custom_components.somnus.observations import record_dhcp_observation
from custom_components.somnus.somnus_local import ZoneMode
from somnus_fake import FakeSomnusPad, build_app
from somnus_fake.pytest_plugin import RunningFakePad

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

EXPECTED_EN_INVALID_IP = (
    "Enter the pad's IP address, for example 192.0.2.50. "
    "You can find it in your router's list of connected devices."
)


def _block_dns(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fail every asyncio getaddrinfo lookup with EAI_AGAIN and record attempted hosts."""
    loop = asyncio.get_running_loop()
    calls: list[str] = []

    async def _fail_lookup(host: Any, *_args: Any, **_kwargs: Any) -> list[Any]:
        calls.append(str(host))
        raise socket.gaierror(socket.EAI_AGAIN, "DNS outage")

    monkeypatch.setattr(loop, "getaddrinfo", _fail_lookup)
    return calls


@pytest.mark.parametrize(
    "bad_input",
    [
        "bedroom.home.arpa",
        "somnus.local",
        "localhost",
        "http://192.0.2.10",
        "192.0.2.10:8080",
        "[192.0.2.10]",
        "fe80::1%eth@0",
        "   ",
    ],
)
async def test_all_owner_flows_reject_hostnames_before_network(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
    bad_input: str,
) -> None:
    """Manual add, Reconfigure, Repairs enter_address, and Repairs retry reject non-IPs."""
    routes: dict[str, int] = {IP: fake_pad.port, bad_input: fake_pad.port}
    _patch_loopback_host_map(monkeypatch, routes)
    dns_calls = _block_dns(monkeypatch)

    # 1. Manual add rejects before any HTTP request or DNS lookup.
    fake_pad.pad.requests.clear()
    user_form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    user_res = await hass.config_entries.flow.async_configure(
        user_form["flow_id"],
        {CONF_HOST: bad_input, CONF_PORT: PORT, CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    assert user_res["type"] is FlowResultType.FORM
    assert user_res["errors"] == {CONF_HOST: "invalid_ip"}
    assert fake_pad.pad.requests == []
    assert dns_calls == []

    # Set up a valid entry by IP to test Reconfigure and Repairs.
    entry = _created(dict(await _add_manual_pad(hass, IP)))
    assert entry.state is ConfigEntryState.LOADED

    # 2. Reconfigure rejects before any HTTP request or DNS lookup.
    fake_pad.pad.requests.clear()
    reconf_form = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    reconf_res = await hass.config_entries.flow.async_configure(
        reconf_form["flow_id"], {CONF_HOST: bad_input, CONF_PORT: PORT}
    )
    assert reconf_res["type"] is FlowResultType.FORM
    assert reconf_res["errors"] == {CONF_HOST: "invalid_ip"}
    assert entry.data[CONF_HOST] == IP
    assert fake_pad.pad.requests == []
    assert dns_calls == []

    # Pause entry via DHCP conflict to exercise Repairs enter_address and Repairs retry.
    await _announce(hass, dhcp_watcher, IP, MAC_A)
    await _announce(hass, dhcp_watcher, IP, MAC_B)
    assert entry.data[CONF_ADDRESS_SUSPENDED] is True

    # 3. Repairs enter_address rejects before any HTTP request or DNS lookup.
    fake_pad.pad.requests.clear()
    manager, menu = await _open_repair(hass, entry.entry_id)
    enter_form = await manager.async_configure(menu["flow_id"], {"next_step_id": "enter_address"})
    enter_res = await manager.async_configure(
        enter_form["flow_id"], {CONF_HOST: bad_input, CONF_PORT: PORT}
    )
    assert enter_res["type"] is FlowResultType.FORM
    assert enter_res["errors"] == {CONF_HOST: "invalid_ip"}
    assert fake_pad.pad.requests == []
    assert dns_calls == []

    # 4. Repairs retry (after a failed probe) rejects before any HTTP request or DNS lookup.
    failed_probe = await manager.async_configure(
        enter_res["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: 1}
    )
    assert failed_probe["type"] is FlowResultType.FORM
    assert failed_probe["errors"] == {"base": "cannot_connect"}
    fake_pad.pad.requests.clear()
    retry_res = await manager.async_configure(
        failed_probe["flow_id"], {CONF_HOST: bad_input, CONF_PORT: PORT}
    )
    assert retry_res["type"] is FlowResultType.FORM
    assert retry_res["errors"] == {CONF_HOST: "invalid_ip"}
    assert entry.data[CONF_ADDRESS_SUSPENDED] is True
    assert fake_pad.pad.requests == []
    assert dns_calls == []


def test_ip_parser_edge_cases_and_copy_checks() -> None:
    """IP parser normalizes valid literals, rejects invalid inputs, and copy drops names."""
    assert parse_ip_address(" 192.0.2.50 ") == "192.0.2.50"
    assert parse_ip_address("[2001:0DB8::0001]") == "2001:db8::1"
    assert parse_ip_address("::ffff:192.0.2.50") == "192.0.2.50"
    assert parse_ip_endpoint("192.0.2.50", 8080) == ("192.0.2.50", 8080)

    for bad_host in (None, 123, "", "pad.local", "[127.0.0.1]", "fe80::1%eth@0"):
        with pytest.raises(ValueError):
            parse_ip_address(bad_host)

    for bad_port in (True, False, "8080", 0, 65536):
        with pytest.raises(ValueError):
            parse_ip_endpoint("192.0.2.50", bad_port)

    repo_root = Path(__file__).resolve().parents[2]
    comp_dir = repo_root / "custom_components" / "somnus"
    for rel in ("strings.json", "translations/en.json"):
        payload = json.loads((comp_dir / rel).read_text(encoding="utf-8"))
        assert payload["config"]["error"]["invalid_ip"] == EXPECTED_EN_INVALID_IP
        assert (
            payload["issues"]["address_suspended"]["fix_flow"]["error"]["invalid_ip"]
            == EXPECTED_EN_INVALID_IP
        )
        assert "invalid_host" not in payload["config"]["error"]
        assert "ambiguous_hostname" not in payload["issues"]
        serialized = json.dumps(payload).lower()
        assert "hostname" not in serialized

    for rel in ("translations/de.json", "translations/sv.json"):
        payload = json.loads((comp_dir / rel).read_text(encoding="utf-8"))
        assert "192.0.2.50" in payload["config"]["error"]["invalid_ip"]
        assert (
            "192.0.2.50"
            in (payload["issues"]["address_suspended"]["fix_flow"]["error"]["invalid_ip"])
        )
        assert "ambiguous_hostname" not in payload["issues"]

    readme = (repo_root / "README.md").read_text(encoding="utf-8").lower()
    assert "hostname" not in readme
    assert "dhcp reservation" in readme


async def test_stored_legacy_hostname_fails_setup_and_recovers_via_reconfigure(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stored hostname fails setup cleanly with zero DNS/HTTP and recovers via IP."""
    routes: dict[str, int] = {IP: fake_pad.port, "bedroom.home.arpa": fake_pad.port}
    _patch_loopback_host_map(monkeypatch, routes)
    dns_calls = _block_dns(monkeypatch)

    legacy = MockConfigEntry(
        domain=DOMAIN,
        title="Legacy Named Pad",
        data={CONF_HOST: "bedroom.home.arpa", CONF_PORT: PORT},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    legacy.add_to_hass(hass)

    # Active reservation release ignores invalid stored host cleanly.
    async_reserve_endpoint(hass, (IP, PORT))
    async_release_endpoint_reservation(hass, legacy)

    fake_pad.pad.requests.clear()
    assert not await hass.config_entries.async_setup(legacy.entry_id)
    await hass.async_block_till_done()
    assert legacy.state is ConfigEntryState.SETUP_ERROR
    assert fake_pad.pad.requests == []
    assert dns_calls == []

    # Release the unrelated reservation before Reconfigure targets IP.
    dummy_at_ip = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: IP, CONF_PORT: PORT})
    async_release_endpoint_reservation(hass, dummy_at_ip)

    # Reconfigure opens without prefilling the invalid hostname, rejects names, accepts IP.
    reconf_form = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": legacy.entry_id}
    )
    assert reconf_form["type"] is FlowResultType.FORM
    assert CONF_HOST not in _schema_defaults(reconf_form)

    rejected = await hass.config_entries.flow.async_configure(
        reconf_form["flow_id"], {CONF_HOST: "bedroom.home.arpa", CONF_PORT: PORT}
    )
    assert rejected["type"] is FlowResultType.FORM
    assert rejected["errors"] == {CONF_HOST: "invalid_ip"}
    assert fake_pad.pad.requests == []

    rebound = await hass.config_entries.flow.async_configure(
        rejected["flow_id"], {CONF_HOST: IP, CONF_PORT: PORT}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (rebound["type"], rebound["reason"]) == (FlowResultType.ABORT, "reconfigure_successful")
    assert legacy.data[CONF_HOST] == IP
    assert legacy.state is ConfigEntryState.LOADED
    assert dns_calls == []

    fake_pad.pad.requests.clear()
    await _turn_on(hass, legacy)
    assert _posts(fake_pad.pad) == ["/api/power"]


@pytest.mark.parametrize("restart", [False, True], ids=["warm", "cold"])
async def test_no_duplicate_controllers_during_dns_outage(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
    restart: bool,
) -> None:
    """Hostnames are blocked and all owner flows reject occupied IPs during DNS outage."""
    pad_other = FakeSomnusPad()
    async with TestServer(build_app(pad_other), host=fake_pad.host) as server_other:
        routes: dict[str, int] = {IP: fake_pad.port, Y: server_other.port}
        _patch_loopback_host_map(monkeypatch, routes)
        dns_calls = _block_dns(monkeypatch)

        # Cannot create an incumbent by hostname at all.
        name_form = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        name_res = await hass.config_entries.flow.async_configure(
            name_form["flow_id"],
            {
                CONF_HOST: "bedroom.home.arpa",
                CONF_PORT: PORT,
                CONF_ZONE_MODE: ZoneMode.SINGLE.value,
            },
        )
        assert name_res["type"] is FlowResultType.FORM
        assert name_res["errors"] == {CONF_HOST: "invalid_ip"}
        hass.config_entries.flow.async_abort(name_form["flow_id"])

        # Configure pad A at IP and pad B at Y (then pause B so Repairs paths can target IP).
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        entry_b = await _confirm_card(hass)
        assert entry_a.state is ConfigEntryState.LOADED
        assert entry_b.state is ConfigEntryState.LOADED

        saved = await _snapshot_config_entries(hass, hass_storage)
        runtime: Any = (
            _fresh_ha_from_storage(hass_storage, saved)
            if restart
            else nullcontext((hass, dhcp_watcher))
        )
        async with runtime as (fresh, fresh_watcher):
            _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port, Y: server_other.port})
            entries = {
                e.unique_id: e
                for e in fresh.config_entries.async_entries(DOMAIN, include_ignore=False)
            }
            fresh_a, fresh_b = entries[MAC_A], entries[MAC_B]
            if restart:
                for entry in (fresh_a, fresh_b):
                    if entry.state is ConfigEntryState.NOT_LOADED:
                        await fresh.config_entries.async_setup(entry.entry_id)
                await fresh.async_block_till_done(wait_background_tasks=True)

            # 1. Manual add at IP and IPv4-mapped IPv6 spelling both abort already_configured.
            for candidate in (IP, f"::ffff:{IP}"):
                dup_user = await _add_manual_pad(fresh, candidate)
                assert (dup_user["type"], dup_user["reason"]) == (
                    FlowResultType.ABORT,
                    "already_configured",
                )

            # 2. Reconfigure of B onto A's IP aborts already_configured.
            dup_reconf = await _reconfigure(fresh, fresh_b, IP)
            assert (dup_reconf["type"], dup_reconf["reason"]) == (
                FlowResultType.ABORT,
                "already_configured",
            )

            # 3. Pause B via an unknown pad at Y, then test Repairs enter_address, retry, and
            # use_last_seen targeting A's occupied IP.
            await _announce(fresh, fresh_watcher, Y, "cc:ba:97:00:00:99")
            assert fresh_b.data[CONF_ADDRESS_SUSPENDED] is True

            manager, menu = await _open_repair(fresh, fresh_b.entry_id)
            enter_form = await manager.async_configure(
                menu["flow_id"], {"next_step_id": "enter_address"}
            )
            dup_enter = await manager.async_configure(
                enter_form["flow_id"], {CONF_HOST: IP, CONF_PORT: PORT}
            )
            assert (dup_enter["type"], dup_enter["reason"]) == (
                FlowResultType.ABORT,
                "already_configured",
            )

            # Repairs retry after a failed probe targeting A's IP also aborts.
            manager2, menu2 = await _open_repair(fresh, fresh_b.entry_id)
            enter2 = await manager2.async_configure(
                menu2["flow_id"], {"next_step_id": "enter_address"}
            )
            failed = await manager2.async_configure(
                enter2["flow_id"], {CONF_HOST: "127.0.0.1", CONF_PORT: 1}
            )
            assert failed["errors"] == {"base": "cannot_connect"}
            dup_retry = await manager2.async_configure(
                failed["flow_id"], {CONF_HOST: IP, CONF_PORT: PORT}
            )
            assert (dup_retry["type"], dup_retry["reason"]) == (
                FlowResultType.ABORT,
                "already_configured",
            )

            # Repairs use_last_seen targeting A's occupied IP aborts.
            fresh.config_entries.async_update_entry(
                fresh_b, data={**fresh_b.data, CONF_LAST_SEEN_HOST: IP}
            )
            record_dhcp_observation(fresh, MAC_B, (IP, PORT))
            manager3, menu3 = await _open_repair(fresh, fresh_b.entry_id)
            dup_seen = await manager3.async_configure(
                menu3["flow_id"], {"next_step_id": "use_last_seen"}
            )
            assert (dup_seen["type"], dup_seen["reason"]) == (
                FlowResultType.ABORT,
                "already_configured",
            )

            # Only one controller owns IP, no discovery cards opened, and zero DNS calls occurred.
            owners_at_ip = [
                e
                for e in fresh.config_entries.async_entries(DOMAIN, include_ignore=False)
                if e.data.get(CONF_HOST) == IP
            ]
            assert [e.entry_id for e in owners_at_ip] == [fresh_a.entry_id]
            assert _cards(fresh) == []
            assert dns_calls == []


@pytest.mark.parametrize("restart", [False, True], ids=["warm", "cold"])
async def test_dhcp_always_pauses_and_never_moves_onto_occupied_ip_during_dns_outage(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
    restart: bool,
) -> None:
    """DNS outage never suppresses DHCP pause or triggers a move onto an occupied IP."""
    pad_b = FakeSomnusPad()
    async with TestServer(build_app(pad_b), host=fake_pad.host) as server_b:
        routes: dict[str, int] = {IP: fake_pad.port, Y: server_b.port, Z: fake_pad.port}
        _patch_loopback_host_map(monkeypatch, routes)
        dns_calls = _block_dns(monkeypatch)

        # Part 1: Ignored B takes A's IP during DNS outage -> A pauses, B receives zero requests.
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        ignored_b = await _ignore_open_card(hass, "Ignored B")
        assert ignored_b.source == SOURCE_IGNORE and ignored_b.unique_id == MAC_B

        saved = await _snapshot_config_entries(hass, hass_storage)
        runtime: Any = (
            _fresh_ha_from_storage(hass_storage, saved)
            if restart
            else nullcontext((hass, dhcp_watcher))
        )
        async with runtime as (fresh, fresh_watcher):
            fresh_routes: dict[str, int] = {IP: fake_pad.port, Y: server_b.port, Z: fake_pad.port}
            _patch_loopback_host_map(monkeypatch, fresh_routes)
            (fresh_a,) = fresh.config_entries.async_entries(DOMAIN, include_ignore=False)
            if restart and fresh_a.state is ConfigEntryState.NOT_LOADED:
                await fresh.config_entries.async_setup(fresh_a.entry_id)
                await fresh.async_block_till_done(wait_background_tasks=True)

            fresh_routes[IP] = server_b.port
            pad_b.requests.clear()
            await _announce(fresh, fresh_watcher, IP, MAC_B)
            assert fresh_a.state is ConfigEntryState.SETUP_RETRY
            assert fresh_a.data[CONF_ADDRESS_SUSPENDED] is True
            assert pad_b.requests == []
            with suppress(HomeAssistantError):
                await _turn_on(fresh, fresh_a)
            assert pad_b.requests == []

            # Reconfiguring A to Z restores a loaded controller.
            rebound = await _reconfigure(fresh, fresh_a, Z)
            assert (rebound["type"], rebound["reason"]) == (
                FlowResultType.ABORT,
                "reconfigure_successful",
            )
            assert fresh_a.state is ConfigEntryState.LOADED
            assert fresh_a.data[CONF_HOST] == Z
            assert pad_b.requests == []
            assert dns_calls == []

        # Part 2: Configured B announces A's IP during DNS outage -> both pause, B stays at Y
        # (no automatic move onto occupied IP).
        await hass.config_entries.async_remove(ignored_b.entry_id)
        if entry_a.data[CONF_HOST] != IP or entry_a.data.get(CONF_ADDRESS_SUSPENDED):
            routes[IP] = fake_pad.port
            await _reconfigure(hass, entry_a, IP)
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        entry_b = await _confirm_card(hass)
        assert entry_a.state is ConfigEntryState.LOADED
        assert entry_b.state is ConfigEntryState.LOADED

        saved2 = await _snapshot_config_entries(hass, hass_storage)
        runtime2: Any = (
            _fresh_ha_from_storage(hass_storage, saved2)
            if restart
            else nullcontext((hass, dhcp_watcher))
        )
        async with runtime2 as (fresh2, fresh_watcher2):
            fresh_routes2: dict[str, int] = {IP: fake_pad.port, Y: server_b.port, Z: fake_pad.port}
            _patch_loopback_host_map(monkeypatch, fresh_routes2)
            by_mac = {
                e.unique_id: e
                for e in fresh2.config_entries.async_entries(DOMAIN, include_ignore=False)
            }
            fresh_a2, fresh_b2 = by_mac[MAC_A], by_mac[MAC_B]
            if restart:
                for entry in (fresh_a2, fresh_b2):
                    if entry.state is ConfigEntryState.NOT_LOADED:
                        await fresh2.config_entries.async_setup(entry.entry_id)
                await fresh2.async_block_till_done(wait_background_tasks=True)

            fresh_routes2[IP] = server_b.port
            pad_b.requests.clear()
            await _announce(fresh2, fresh_watcher2, IP, MAC_B)
            assert fresh_a2.state is ConfigEntryState.SETUP_RETRY
            assert fresh_b2.state is ConfigEntryState.SETUP_RETRY
            assert fresh_a2.data[CONF_ADDRESS_SUSPENDED] is True
            assert fresh_b2.data[CONF_ADDRESS_SUSPENDED] is True
            assert fresh_b2.data[CONF_HOST] == Y
            assert pad_b.requests == []
            assert dns_calls == []

            # Control: an unpaused pad still follows DHCP onto a free IP during DNS outage.
            await fresh2.config_entries.async_remove(fresh_b2.entry_id)
            fresh_routes2[IP] = fake_pad.port
            resumed = await _reconfigure(fresh2, fresh_a2, IP)
            assert (resumed["type"], resumed["reason"]) == (
                FlowResultType.ABORT,
                "reconfigure_successful",
            )
            await _announce(fresh2, fresh_watcher2, Z, MAC_A)
            assert fresh_a2.state is ConfigEntryState.LOADED
            assert fresh_a2.data[CONF_HOST] == Z
            assert dns_calls == []
