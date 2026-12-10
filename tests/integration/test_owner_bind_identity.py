"""State-checked owner forms and unified bind identity.

Every discovery runs through Home Assistant's real DHCP watcher and loopback fake pads.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.config_entries import (
    SOURCE_DHCP,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryState,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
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
    _cards,
    _confirm_card,
    _open_repair,
    _reconfigure,
)
from test_discovery_prefill_and_cards import _ignore_open_card, _schema_defaults
from test_stale_discovery import _created, _posts, _turn_on

from custom_components.somnus.const import (
    CONF_ADDRESS_SUSPENDED,
    CONF_ZONE_MODE,
    DOMAIN,
    ISSUE_ADDRESS_SUSPENDED,
)
from somnus_fake import FakeSomnusPad, build_app
from somnus_fake.pytest_plugin import RunningFakePad

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


async def test_open_active_reconfigure_cannot_undo_dhcp_pause(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Reconfigure form opened before a DHCP pause never resumes the wrong pad."""
    other = FakeSomnusPad()
    async with TestServer(build_app(other), host=fake_pad.host) as server_b:
        routes = {IP: fake_pad.port}
        _patch_loopback_host_map(monkeypatch, routes)
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry = await _confirm_card(hass)

        manager = hass.config_entries.flow
        form = await manager.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        defaults = _schema_defaults(form)
        assert defaults == {CONF_HOST: IP, CONF_PORT: PORT}

        routes[IP] = server_b.port
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert entry.data[CONF_ADDRESS_SUSPENDED] is True

        other.requests.clear()
        result = await manager.async_configure(form["flow_id"], defaults)
        await hass.async_block_till_done(wait_background_tasks=True)

        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert entry.data[CONF_ADDRESS_SUSPENDED] is True
        assert other.requests == []
        assert _posts(other) == []
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "entry_changed"}
        assert _schema_defaults(result) == {CONF_PORT: PORT}

        # Owner's deliberate action on the fresh form resumes pad A at Z without touching B.
        routes[Z] = fake_pad.port
        fake_pad.pad.requests.clear()
        recovered = await manager.async_configure(
            result["flow_id"], {CONF_HOST: Z, CONF_PORT: PORT}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        assert (recovered["type"], recovered["reason"]) == (
            FlowResultType.ABORT,
            "reconfigure_successful",
        )
        assert entry.data[CONF_HOST] == Z
        assert entry.unique_id == MAC_A
        assert entry.state is ConfigEntryState.LOADED
        await _turn_on(hass, entry)
        assert _posts(fake_pad.pad) == ["/api/power"]
        assert other.requests == []


async def test_reconfigure_macless_entry_to_observed_address_binds_identity(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconfiguring a MAC-less entry to a discovered IP binds its MAC and drops its card."""
    other = FakeSomnusPad()
    async with TestServer(build_app(other), host=fake_pad.host) as server_b:
        routes = {IP: fake_pad.port}
        _patch_loopback_host_map(monkeypatch, routes)
        entry = _created(dict(await _add_manual_pad(hass, IP)))
        assert entry.unique_id is None

        del routes[IP]
        routes[Y] = fake_pad.port
        await _announce(hass, dhcp_watcher, Y, MAC_A)
        (card,) = _cards(hass)
        assert card["context"]["unique_id"] == MAC_A

        result = await _reconfigure(hass, entry, Y)
        assert (result["type"], result["reason"]) == (
            FlowResultType.ABORT,
            "reconfigure_successful",
        )
        assert entry.unique_id == MAC_A
        assert _cards(hass) == []

        routes[Y] = server_b.port
        other.requests.clear()
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert entry.data[CONF_ADDRESS_SUSPENDED] is True
        assert entry.unique_id == MAC_A
        assert other.requests == []
        assert _posts(other) == []

        # Owner recovery at Z restores original pad A with zero requests to replacement B.
        routes[Z] = fake_pad.port
        fake_pad.pad.requests.clear()
        recovered = await _reconfigure(hass, entry, Z)
        assert (recovered["type"], recovered["reason"]) == (
            FlowResultType.ABORT,
            "reconfigure_successful",
        )
        assert entry.data[CONF_HOST] == Z
        assert entry.unique_id == MAC_A
        assert entry.state is ConfigEntryState.LOADED
        await _turn_on(hass, entry)
        assert _posts(fake_pad.pad) == ["/api/power"]
        assert other.requests == []


async def test_reconfigure_mid_validation_pause_and_removal(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconfigure checks generation again under the lock after validation and on removal."""
    pad_b = FakeSomnusPad()
    race_action: str | None = None
    target_entry_id: str | None = None

    @web.middleware
    async def _race_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
        nonlocal race_action
        if race_action is not None and request.path == "/api/state":
            action = race_action
            race_action = None
            if action == "pause":
                dhcp_watcher.async_process_client(IP, "somnuslabsleeppad", MAC_B.replace(":", ""))
                await asyncio.sleep(0)
            elif action == "pause_fail":
                dhcp_watcher.async_process_client(IP, "somnuslabsleeppad", MAC_C.replace(":", ""))
                await asyncio.sleep(0)
                return web.Response(status=500)
            elif action == "remove" and target_entry_id is not None:
                await hass.config_entries.async_remove(target_entry_id)
        return await handler(request)

    racing_app = build_app(pad_b)
    racing_app.middlewares.append(_race_middleware)
    async with TestServer(racing_app, host=fake_pad.host) as server_b:
        routes = {IP: fake_pad.port, Y: server_b.port, Z: fake_pad.port}
        _patch_loopback_host_map(monkeypatch, routes)
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry = await _confirm_card(hass)
        manager = hass.config_entries.flow

        # 1. Pause arrives mid-validation while Reconfigure probe succeeds: lock check rejects.
        form = await manager.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        race_action = "pause"
        refreshed = await manager.async_configure(form["flow_id"], {CONF_HOST: Y, CONF_PORT: PORT})
        await hass.async_block_till_done(wait_background_tasks=True)
        assert refreshed["type"] is FlowResultType.FORM
        assert refreshed["errors"] == {"base": "entry_changed"}
        assert _schema_defaults(refreshed) == {CONF_PORT: PORT}
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert entry.data[CONF_ADDRESS_SUSPENDED] is True
        assert _posts(pad_b) == []

        # Resume on the fresh form, then verify pause during a failing probe refreshes cleanly.
        resumed = await manager.async_configure(
            refreshed["flow_id"], {CONF_HOST: Z, CONF_PORT: PORT}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        assert resumed["reason"] == "reconfigure_successful"
        routes[IP] = fake_pad.port
        await _reconfigure(hass, entry, IP)

        form_fail = await manager.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        race_action = "pause_fail"
        refreshed_fail = await manager.async_configure(
            form_fail["flow_id"], {CONF_HOST: Y, CONF_PORT: PORT}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        assert refreshed_fail["type"] is FlowResultType.FORM
        assert refreshed_fail["errors"] == {"base": "entry_changed"}
        assert _schema_defaults(refreshed_fail) == {CONF_PORT: PORT}
        assert entry.state is ConfigEntryState.SETUP_RETRY

        # 2. Entry removed mid-validation aborts cleanly with entry_changed.
        form_rm = await manager.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        target_entry_id = entry.entry_id
        race_action = "remove"
        aborted = await manager.async_configure(form_rm["flow_id"], {CONF_HOST: Y, CONF_PORT: PORT})
        await hass.async_block_till_done(wait_background_tasks=True)
        assert (aborted["type"], aborted["reason"]) == (FlowResultType.ABORT, "entry_changed")
        assert hass.config_entries.async_get_entry(entry.entry_id) is None


async def test_reconfigure_preserves_existing_mac_and_held_evidence(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconfigure preserves an existing MAC and retains held MAC comparison evidence."""
    pad_b, pad_c = FakeSomnusPad(), FakeSomnusPad()
    async with (
        TestServer(build_app(pad_b), host=fake_pad.host) as server_b,
        TestServer(build_app(pad_c), host=fake_pad.host) as server_c,
    ):
        routes = {
            IP: fake_pad.port,
            Y: server_b.port,
            Z: fake_pad.port,
            "192.0.2.85": fake_pad.port,
        }
        _patch_loopback_host_map(monkeypatch, routes)

        # 1. Existing MAC is preserved even if another unheld MAC was observed at the target IP.
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        identified = await _confirm_card(hass)
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        moved = await _reconfigure(hass, identified, Y)
        assert moved["reason"] == "reconfigure_successful"
        assert identified.unique_id == MAC_A
        assert _cards(hass) == []
        await hass.config_entries.async_remove(identified.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

        # 2. MAC-less entry reconfigured to IP where ignored MAC_B is observed retains MAC_B,
        # so unknown MAC_C later taking Y pauses the entry with zero requests to C.
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        await _ignore_open_card(hass, "Ignored B")
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        macless = _created(dict(await _add_manual_pad(hass, "192.0.2.85")))
        assert macless.unique_id is None
        rebound = await _reconfigure(hass, macless, Y)
        assert rebound["reason"] == "reconfigure_successful"
        assert macless.unique_id is None

        routes[Y] = server_c.port
        pad_c.requests.clear()
        await _announce(hass, dhcp_watcher, Y, MAC_C)
        assert macless.state is ConfigEntryState.SETUP_RETRY
        assert macless.data[CONF_ADDRESS_SUSPENDED] is True
        assert macless.unique_id is None
        assert pad_c.requests == []


async def test_r12_user_step_open_form_conflict_and_ip_evidence(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """User step: open form rejects taken address without probing and claims free DHCP MAC."""
    pad_b = FakeSomnusPad()
    async with TestServer(build_app(pad_b), host=fake_pad.host) as server_b:
        routes = {
            IP: fake_pad.port,
            Y: fake_pad.port,
            Z: fake_pad.port,
        }
        _patch_loopback_host_map(monkeypatch, routes)

        # While manual form is open, IP is claimed and confirmed; submit aborts cleanly.
        form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        assert _schema_defaults(form) == {CONF_PORT: PORT, CONF_ZONE_MODE: "single"}
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        dhcp_card = next(c for c in _cards(hass) if c["context"]["source"] == SOURCE_DHCP)
        await hass.config_entries.flow.async_configure(
            dhcp_card["flow_id"], {CONF_ZONE_MODE: "single"}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        routes[IP] = server_b.port
        pad_b.requests.clear()
        aborted = await hass.config_entries.flow.async_configure(
            form["flow_id"], {CONF_HOST: IP, CONF_PORT: PORT, CONF_ZONE_MODE: "single"}
        )
        assert (aborted["type"], aborted["reason"]) == (FlowResultType.ABORT, "already_configured")
        assert pad_b.requests == []

        # Manual add at Z while MAC_C is observed at Z claims MAC_C and dismisses its card,
        # so MAC_B later taking Z pauses the entry with zero requests to B.
        await _announce(hass, dhcp_watcher, Z, MAC_C)
        entry = _created(dict(await _add_manual_pad(hass, Z)))
        assert entry.unique_id == MAC_C
        assert _cards(hass) == []
        routes[Z] = server_b.port
        pad_b.requests.clear()
        await _announce(hass, dhcp_watcher, Z, MAC_B)
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert entry.data[CONF_ADDRESS_SUSPENDED] is True
        assert pad_b.requests == []


async def test_r12_discovery_confirm_keeps_mac_and_rejects_stale_card(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovery confirm: stale card never touches replacement; confirmed entry keeps MAC."""
    pad_b = FakeSomnusPad()
    async with TestServer(build_app(pad_b), host=fake_pad.host) as server_b:
        routes = {IP: fake_pad.port}
        _patch_loopback_host_map(monkeypatch, routes)

        # Card for A at IP is superseded when B takes IP; confirming stale card fails.
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        (card_a,) = _cards(hass)
        routes[IP] = server_b.port
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        pad_b.requests.clear()
        with pytest.raises(UnknownFlow):
            await hass.config_entries.flow.async_configure(
                card_a["flow_id"], {CONF_ZONE_MODE: "single"}
            )
        assert pad_b.requests == []

        # Confirming B's current card binds MAC_B via resolve_bind_identity; later C
        # taking IP pauses B with zero requests to C.
        entry_b = await _confirm_card(hass)
        assert entry_b.unique_id == MAC_B
        pad_c = FakeSomnusPad()
        async with TestServer(build_app(pad_c), host=fake_pad.host) as server_c:
            routes[IP] = server_c.port
            pad_c.requests.clear()
            await _announce(hass, dhcp_watcher, IP, MAC_C)
            assert entry_b.state is ConfigEntryState.SETUP_RETRY
            assert entry_b.unique_id == MAC_B
            assert pad_c.requests == []


async def test_r12_repairs_use_last_seen_stale_generation_and_identity(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repairs use_last_seen: stale menu after resume aborts; fresh tap preserves MAC."""
    pad_b, pad_c = FakeSomnusPad(), FakeSomnusPad()
    fail_and_resume = False
    resume_entry: Any = None

    @web.middleware
    async def _fail_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
        nonlocal fail_and_resume
        if fail_and_resume and request.path == "/api/state":
            fail_and_resume = False
            await _reconfigure(hass, resume_entry, Z)
            return web.Response(status=500)
        return await handler(request)

    racing_app = build_app(pad_b)
    racing_app.middlewares.append(_fail_middleware)
    async with (
        TestServer(racing_app, host=fake_pad.host) as server_b,
        TestServer(build_app(pad_c), host=fake_pad.host) as server_c,
    ):
        routes = {
            IP: fake_pad.port,
            Y: fake_pad.port,
            Z: fake_pad.port,
            "192.0.2.86": server_b.port,
        }
        _patch_loopback_host_map(monkeypatch, routes)
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)

        routes[IP] = server_b.port
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        await _announce(hass, dhcp_watcher, Y, MAC_A)

        # Open Repairs offering Y, resume A at Z via Reconfigure, then click use_last_seen.
        manager, stale_menu = await _open_repair(hass, entry_a.entry_id)
        assert "use_last_seen" in stale_menu["menu_options"]
        resumed = await _reconfigure(hass, entry_a, Z)
        assert resumed["reason"] == "reconfigure_successful"
        routes[Y] = server_b.port
        pad_b.requests.clear()
        aborted = await manager.async_configure(
            stale_menu["flow_id"], {"next_step_id": "use_last_seen"}
        )
        assert (aborted["type"], aborted["reason"]) == (FlowResultType.ABORT, "entry_changed")
        assert entry_a.state is ConfigEntryState.LOADED
        assert entry_a.data[CONF_HOST] == Z
        assert pad_b.requests == []

        # Pause A again, fail probe while A is resumed elsewhere.
        routes[Z] = server_c.port
        await _announce(hass, dhcp_watcher, Z, MAC_C)
        await _announce(hass, dhcp_watcher, "192.0.2.86", MAC_A)
        routes[Z] = fake_pad.port
        manager, menu_race = await _open_repair(hass, entry_a.entry_id)
        resume_entry = entry_a
        fail_and_resume = True
        raced = await manager.async_configure(
            menu_race["flow_id"], {"next_step_id": "use_last_seen"}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        assert (raced["type"], raced["reason"]) == (FlowResultType.ABORT, "entry_changed")
        assert entry_a.state is ConfigEntryState.LOADED
        assert entry_a.data[CONF_HOST] == Z

        # Fresh Repairs use_last_seen preserves MAC_A; later C at Y pauses with zero reads.
        routes.update({Z: server_b.port, Y: fake_pad.port})
        await _announce(hass, dhcp_watcher, Z, MAC_B)
        await _announce(hass, dhcp_watcher, Y, MAC_A)
        manager, fresh_menu = await _open_repair(hass, entry_a.entry_id)
        done = await manager.async_configure(
            fresh_menu["flow_id"], {"next_step_id": "use_last_seen"}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        assert done["type"] is FlowResultType.CREATE_ENTRY
        assert entry_a.unique_id == MAC_A
        assert entry_a.data[CONF_HOST] == Y

        routes[Y] = server_c.port
        pad_c.requests.clear()
        await _announce(hass, dhcp_watcher, Y, MAC_C)
        assert entry_a.state is ConfigEntryState.SETUP_RETRY
        assert entry_a.unique_id == MAC_A
        assert pad_c.requests == []


async def test_repairs_enter_address_checks_generation_before_and_during_probe(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repairs enter_address checks generation before validation and under lock at commit."""
    pad_b = FakeSomnusPad()
    race_action: str | None = None
    target_entry_id: str | None = None

    @web.middleware
    async def _race_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
        nonlocal race_action
        if race_action is not None and request.path == "/api/state":
            action = race_action
            race_action = None
            if action == "repause":
                dhcp_watcher.async_process_client(
                    "192.0.2.88", "somnuslabsleeppad", MAC_A.replace(":", "")
                )
                await asyncio.sleep(0)
            elif action == "remove" and target_entry_id is not None:
                await hass.config_entries.async_remove(target_entry_id)
        return await handler(request)

    racing_app = build_app(pad_b)
    racing_app.middlewares.append(_race_middleware)
    async with TestServer(racing_app, host=fake_pad.host) as server_b:
        routes = {IP: fake_pad.port, Y: server_b.port, Z: fake_pad.port}
        _patch_loopback_host_map(monkeypatch, routes)
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)

        routes[IP] = server_b.port
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        assert entry_a.state is ConfigEntryState.SETUP_RETRY

        # 1. Re-paused while enter_address form is open: zero requests to B, fresh empty form.
        manager, menu = await _open_repair(hass, entry_a.entry_id)
        form = await manager.async_configure(menu["flow_id"], {"next_step_id": "enter_address"})
        assert _schema_defaults(form) == {CONF_PORT: PORT}
        await _announce(hass, dhcp_watcher, Z, MAC_A)
        pad_b.requests.clear()
        refreshed = await manager.async_configure(form["flow_id"], {CONF_HOST: IP, CONF_PORT: PORT})
        assert refreshed["type"] is FlowResultType.FORM
        assert refreshed["errors"] == {"base": "entry_changed"}
        assert _schema_defaults(refreshed) == {CONF_PORT: PORT}
        assert pad_b.requests == []

        # 2. Mid-validation re-pause under endpoint lock refuses to commit and refreshes form.
        race_action = "repause"
        mid_refreshed = await manager.async_configure(
            refreshed["flow_id"], {CONF_HOST: Y, CONF_PORT: PORT}
        )
        await hass.async_block_till_done(wait_background_tasks=True)

        assert mid_refreshed["type"] is FlowResultType.FORM
        assert mid_refreshed["errors"] == {"base": "entry_changed"}
        assert entry_a.state is ConfigEntryState.SETUP_RETRY
        assert _posts(pad_b) == []

        # Deliberate submit on fresh form resumes A at Z.
        resumed = await manager.async_configure(
            mid_refreshed["flow_id"], {CONF_HOST: Z, CONF_PORT: PORT}
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        assert resumed["type"] is FlowResultType.CREATE_ENTRY
        assert entry_a.state is ConfigEntryState.LOADED
        assert entry_a.data[CONF_HOST] == Z

        # 3. Stale enter_address after entry resumed elsewhere aborts with entry_changed.
        routes[Z] = server_b.port
        await _announce(hass, dhcp_watcher, Z, MAC_B)
        manager, menu_open = await _open_repair(hass, entry_a.entry_id)
        form_open = await manager.async_configure(
            menu_open["flow_id"], {"next_step_id": "enter_address"}
        )
        routes[Z] = fake_pad.port
        await _reconfigure(hass, entry_a, Z)
        pad_b.requests.clear()
        aborted = await manager.async_configure(
            form_open["flow_id"], {CONF_HOST: Y, CONF_PORT: PORT}
        )
        assert (aborted["type"], aborted["reason"]) == (FlowResultType.ABORT, "entry_changed")
        assert pad_b.requests == []
        assert entry_a.state is ConfigEntryState.LOADED

        # 4. Entry removed mid-validation in enter_address closes cleanly without error.
        routes[Z] = server_b.port
        await _announce(hass, dhcp_watcher, Z, MAC_C)
        manager, menu_rm = await _open_repair(hass, entry_a.entry_id)
        form_rm = await manager.async_configure(
            menu_rm["flow_id"], {"next_step_id": "enter_address"}
        )
        target_entry_id = entry_a.entry_id
        race_action = "remove"
        closed = await manager.async_configure(form_rm["flow_id"], {CONF_HOST: Y, CONF_PORT: PORT})
        await hass.async_block_till_done(wait_background_tasks=True)
        assert closed["type"] is FlowResultType.CREATE_ENTRY
        assert hass.config_entries.async_get_entry(entry_a.entry_id) is None


async def test_repairs_enter_address_binds_unheld_mac_and_retains_held_mac(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repairs enter_address applies the shared identity rule (unheld, held, existing)."""
    pad_b, pad_c = FakeSomnusPad(), FakeSomnusPad()
    async with (
        TestServer(build_app(pad_b), host=fake_pad.host) as server_b,
        TestServer(build_app(pad_c), host=fake_pad.host) as server_c,
    ):
        routes = {IP: fake_pad.port, Y: server_b.port, Z: fake_pad.port}
        _patch_loopback_host_map(monkeypatch, routes)

        # Ignore MAC_B so it can pause a MAC-less entry while keeping the entry MAC-less.
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        await _ignore_open_card(hass, "Ignored B")

        # 1. Paused MAC-less entry moved via Repairs enter_address to Z where unheld MAC_A is
        # observed claims MAC_A and dismisses MAC_A's discovery card.
        entry_1 = _created(dict(await _add_manual_pad(hass, IP)))
        assert entry_1.unique_id is None
        routes[IP] = server_b.port
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        assert entry_1.state is ConfigEntryState.SETUP_RETRY
        assert entry_1.unique_id is None

        await _announce(hass, dhcp_watcher, Z, MAC_A)
        (card_a,) = _cards(hass)
        assert card_a["context"]["unique_id"] == MAC_A

        manager, menu = await _open_repair(hass, entry_1.entry_id)
        form = await manager.async_configure(menu["flow_id"], {"next_step_id": "enter_address"})
        done = await manager.async_configure(form["flow_id"], {CONF_HOST: Z, CONF_PORT: PORT})
        await hass.async_block_till_done(wait_background_tasks=True)
        assert done["type"] is FlowResultType.CREATE_ENTRY
        assert entry_1.unique_id == MAC_A
        assert _cards(hass) == []

        routes[Z] = server_c.port
        pad_c.requests.clear()
        await _announce(hass, dhcp_watcher, Z, MAC_C)
        assert entry_1.state is ConfigEntryState.SETUP_RETRY
        assert entry_1.unique_id == MAC_A
        assert pad_c.requests == []

        # 2. Paused MAC-less entry bound via Repairs enter_address to IP where held MAC_B is
        # observed retains MAC_B so later unknown MAC_C at IP pauses with zero reads to C.
        await hass.config_entries.async_remove(entry_1.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        routes[Y] = fake_pad.port
        entry_2 = _created(dict(await _add_manual_pad(hass, Y)))
        routes[Y] = server_b.port
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        assert entry_2.state is ConfigEntryState.SETUP_RETRY
        assert entry_2.unique_id is None

        manager, menu2 = await _open_repair(hass, entry_2.entry_id)
        form2 = await manager.async_configure(menu2["flow_id"], {"next_step_id": "enter_address"})
        done2 = await manager.async_configure(form2["flow_id"], {CONF_HOST: Y, CONF_PORT: PORT})
        await hass.async_block_till_done(wait_background_tasks=True)
        assert done2["type"] is FlowResultType.CREATE_ENTRY
        assert entry_2.unique_id is None

        routes[Y] = server_c.port
        pad_c.requests.clear()
        await _announce(hass, dhcp_watcher, Y, MAC_C)
        assert entry_2.state is ConfigEntryState.SETUP_RETRY
        assert entry_2.unique_id is None
        assert pad_c.requests == []


async def test_repairs_remove_rejects_stale_menu_after_resume_or_new_pause(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repairs remove refuses to delete an entry changed since the menu opened."""
    pad_b = FakeSomnusPad()
    async with TestServer(build_app(pad_b), host=fake_pad.host) as server_b:
        routes = {IP: fake_pad.port, Z: fake_pad.port}
        _patch_loopback_host_map(monkeypatch, routes)
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)

        routes[IP] = server_b.port
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        assert entry_a.state is ConfigEntryState.SETUP_RETRY

        # 1. Pad A is seen alive at Z while Repairs menu is open: stale remove aborts safely.
        manager, stale_menu_1 = await _open_repair(hass, entry_a.entry_id)
        assert stale_menu_1["menu_options"] == ["enter_address", "remove"]
        await _announce(hass, dhcp_watcher, Z, MAC_A)
        aborted_1 = await manager.async_configure(
            stale_menu_1["flow_id"], {"next_step_id": "remove"}
        )
        assert (aborted_1["type"], aborted_1["reason"]) == (FlowResultType.ABORT, "entry_changed")
        assert hass.config_entries.async_get_entry(entry_a.entry_id) is not None

        # 2. Entry is resumed via Reconfigure while Repairs menu is open: stale remove aborts.
        manager, stale_menu_2 = await _open_repair(hass, entry_a.entry_id)
        resumed = await _reconfigure(hass, entry_a, Z)
        assert resumed["reason"] == "reconfigure_successful"
        aborted_2 = await manager.async_configure(
            stale_menu_2["flow_id"], {"next_step_id": "remove"}
        )
        assert (aborted_2["type"], aborted_2["reason"]) == (FlowResultType.ABORT, "entry_changed")
        assert entry_a.state is ConfigEntryState.LOADED
        assert entry_a.data[CONF_HOST] == Z

        # 3. Fresh Repairs menu after a new pause still removes the entry cleanly.
        routes[Z] = server_b.port
        await _announce(hass, dhcp_watcher, Z, MAC_B)
        manager, fresh_menu = await _open_repair(hass, entry_a.entry_id)
        removed = await manager.async_configure(fresh_menu["flow_id"], {"next_step_id": "remove"})
        await hass.async_block_till_done(wait_background_tasks=True)
        assert removed["type"] is FlowResultType.CREATE_ENTRY
        assert hass.config_entries.async_get_entry(entry_a.entry_id) is None


def test_r12_entry_changed_translations_present_in_all_locales() -> None:
    """Every locale defines entry_changed for both config flow and Repairs fix flow."""
    comp_dir = Path(__file__).resolve().parents[2] / "custom_components" / "somnus"
    for rel in (
        "strings.json",
        "translations/en.json",
        "translations/de.json",
        "translations/sv.json",
    ):
        payload = json.loads((comp_dir / rel).read_text(encoding="utf-8"))
        assert payload["config"]["error"]["entry_changed"]
        assert payload["config"]["abort"]["entry_changed"]
        fix_flow = payload["issues"][ISSUE_ADDRESS_SUSPENDED]["fix_flow"]
        assert fix_flow["error"]["entry_changed"]
        assert fix_flow["abort"]["entry_changed"]
