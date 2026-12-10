"""No DHCP form prefills, manual setup after discovery, one card per IP.

Every discovery runs through Home Assistant's real DHCP watcher and loopback fake pads.
"""

from __future__ import annotations

from typing import Any

from aiohttp.test_utils import TestServer
from homeassistant.config_entries import (
    SOURCE_IGNORE,
    SOURCE_RECONFIGURE,
    ConfigEntryState,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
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
)
from test_stale_discovery import _created, _posts, _turn_on

from custom_components.somnus.const import (
    CONF_ADDRESS_SUSPENDED,
    CONF_LAST_SEEN_HOST,
    CONF_ZONE_MODE,
    DOMAIN,
)
from somnus_fake import FakeSomnusPad, build_app
from somnus_fake.pytest_plugin import RunningFakePad

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


def _schema_defaults(form: dict[str, Any]) -> dict[str, Any]:
    """Return any prefilled default values from a form's data_schema."""
    return {
        str(key.schema): key.default()
        for key in form["data_schema"].schema
        if callable(key.default)
    }


async def _ignore_open_card(hass: HomeAssistant, title: str) -> Any:
    """Ignore the single open discovery card and return the created ignore entry."""
    (card,) = _cards(hass)
    ctx = card["context"]
    ignored = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_IGNORE, "discovery_key": ctx["discovery_key"]},
        data={"unique_id": ctx["unique_id"], "title": title},
    )
    assert ignored["result"].source == SOURCE_IGNORE
    return ignored["result"]


async def test_retry_after_failed_last_seen(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failed one-tap Repairs retry form never prefills the DHCP address."""
    pad_b = FakeSomnusPad()
    async with TestServer(build_app(pad_b), host=fake_pad.host) as server_b:
        routes = {IP: fake_pad.port}
        _patch_loopback_host_map(monkeypatch, routes)
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)

        routes.update({IP: server_b.port, Y: fake_pad.port})
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        await _announce(hass, dhcp_watcher, Y, MAC_A)

        manager, menu = await _open_repair(hass, entry_a.entry_id)
        assert menu["description_placeholders"]["last_seen_host"] == Y
        fake_pad.pad.fail_next()
        form = await manager.async_configure(menu["flow_id"], {"next_step_id": "use_last_seen"})
        assert form["step_id"] == "enter_address"
        assert form["errors"]["base"] == "not_somnus"
        defaults = _schema_defaults(form)

        routes[Y] = server_b.port
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        assert CONF_LAST_SEEN_HOST not in entry_a.data
        (card,) = _cards(hass)
        assert card["context"]["unique_id"] == MAC_B

        fake_pad.pad.requests.clear()
        pad_b.requests.clear()
        if CONF_HOST in defaults:
            await manager.async_configure(form["flow_id"], defaults)
            await hass.async_block_till_done(wait_background_tasks=True)
            if entry_a.state is ConfigEntryState.LOADED:
                await _turn_on(hass, entry_a)
        assert _posts(pad_b) == []
        assert defaults == {CONF_PORT: PORT}

        # Owner can still type A's verified address Z and resume control of A alone.
        routes[Z] = fake_pad.port
        resumed = await manager.async_configure(form["flow_id"], {CONF_HOST: Z, CONF_PORT: PORT})
        await hass.async_block_till_done(wait_background_tasks=True)
        assert resumed["type"] is FlowResultType.CREATE_ENTRY
        assert entry_a.state is ConfigEntryState.LOADED
        assert entry_a.data[CONF_HOST] == Z
        await _turn_on(hass, entry_a)
        assert _posts(fake_pad.pad) == ["/api/power"]
        assert _posts(pad_b) == []


@pytest.mark.parametrize("source", ["repair", "reconfigure"])
async def test_no_dhcp_prefill_after_swap(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
) -> None:
    """Neither Repairs enter_address nor Reconfigure prefills a DHCP address after swap."""
    pad_b, pad_c = FakeSomnusPad(), FakeSomnusPad()
    async with (
        TestServer(build_app(pad_b), host=fake_pad.host) as server_b,
        TestServer(build_app(pad_c), host=fake_pad.host) as server_c,
    ):
        routes = {IP: fake_pad.port, Y: server_b.port}
        _patch_loopback_host_map(monkeypatch, routes)
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        entry_a = await _confirm_card(hass)
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        entry_b = await _confirm_card(hass)

        routes.update({IP: server_b.port, Y: fake_pad.port})
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        await _announce(hass, dhcp_watcher, Y, MAC_A)

        manager, menu = await _open_repair(hass, entry_a.entry_id)
        await manager.async_configure(menu["flow_id"], {"next_step_id": "use_last_seen"})
        await hass.async_block_till_done(wait_background_tasks=True)
        assert CONF_HOST not in entry_b.data

        if source == "repair":
            manager, menu = await _open_repair(hass, entry_b.entry_id)
            form = await manager.async_configure(menu["flow_id"], {"next_step_id": "enter_address"})
        else:
            manager = hass.config_entries.flow
            form = await manager.async_init(
                DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry_b.entry_id}
            )
        defaults = _schema_defaults(form)

        routes[IP] = server_c.port
        await _announce(hass, dhcp_watcher, IP, MAC_C)
        assert CONF_LAST_SEEN_HOST not in entry_b.data

        pad_b.requests.clear()
        pad_c.requests.clear()
        if CONF_HOST in defaults:
            await manager.async_configure(form["flow_id"], defaults)
            await hass.async_block_till_done(wait_background_tasks=True)
            if entry_b.state is ConfigEntryState.LOADED:
                await _turn_on(hass, entry_b)
        assert _posts(pad_c) == []
        assert defaults == {CONF_PORT: PORT}

        # Owner can type B's verified address Z and resume B without touching C.
        routes[Z] = server_b.port
        resumed = await manager.async_configure(form["flow_id"], {CONF_HOST: Z, CONF_PORT: PORT})
        await hass.async_block_till_done(wait_background_tasks=True)
        expected_type = FlowResultType.CREATE_ENTRY if source == "repair" else FlowResultType.ABORT
        assert resumed["type"] is expected_type
        assert entry_b.state is ConfigEntryState.LOADED
        assert entry_b.data[CONF_HOST] == Z
        await _turn_on(hass, entry_b)
        assert _posts(pad_b) == ["/api/power"]
        assert _posts(pad_c) == []


@pytest.mark.parametrize("ignore_b", [True, False])
async def test_manual_setup_after_discovery_preserves_identity(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
    ignore_b: bool,
) -> None:
    """Manual setup at a discovered IP binds the current MAC and dismisses its card."""
    pad_b = FakeSomnusPad()
    async with TestServer(build_app(pad_b), host=fake_pad.host) as server_b:
        routes = {IP: fake_pad.port, Y: server_b.port}
        _patch_loopback_host_map(monkeypatch, routes)
        if ignore_b:
            await _announce(hass, dhcp_watcher, Y, MAC_B)
            await _ignore_open_card(hass, "Other pad")

        await _announce(hass, dhcp_watcher, IP, MAC_A)
        (card,) = _cards(hass)
        assert card["context"]["unique_id"] == MAC_A

        entry_a = _created(dict(await _add_manual_pad(hass, IP)))
        id_at_create = entry_a.unique_id
        cards_after_manual = _cards(hass)

        routes[IP] = server_b.port
        fake_pad.pad.requests.clear()
        pad_b.requests.clear()
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        if entry_a.state is ConfigEntryState.LOADED:
            await _turn_on(hass, entry_a)

        assert _posts(pad_b) == []
        assert id_at_create == MAC_A
        assert cards_after_manual == []
        assert entry_a.unique_id == MAC_A
        assert entry_a.state is ConfigEntryState.SETUP_RETRY
        assert entry_a.data[CONF_ADDRESS_SUSPENDED] is True
        assert _cards(hass) == []


async def test_new_occupant_dismisses_earlier_discovery_card(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new MAC claiming an address dismisses any earlier discovery card for that IP."""
    pad_b = FakeSomnusPad()
    async with TestServer(build_app(pad_b), host=fake_pad.host) as server_b:
        routes = {IP: fake_pad.port}
        _patch_loopback_host_map(monkeypatch, routes)
        await _announce(hass, dhcp_watcher, IP, MAC_A)
        (old_card,) = _cards(hass)
        assert old_card["context"]["unique_id"] == MAC_A

        routes[IP] = server_b.port
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        ids = [card["context"]["unique_id"] for card in _cards(hass)]
        assert ids == [MAC_B]
        with pytest.raises(UnknownFlow):
            await hass.config_entries.flow.async_configure(
                old_card["flow_id"], {CONF_ZONE_MODE: "single"}
            )

        fake_pad.pad.requests.clear()
        pad_b.requests.clear()
        current = await _confirm_card(hass)
        await _turn_on(hass, current)
        assert current.unique_id == MAC_B
        assert _posts(pad_b) == ["/api/power"]
        assert _posts(fake_pad.pad) == []


async def test_active_reconfigure_prefills_confirmed_bound_host(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Active Reconfigure still prefills the confirmed bound host; paused leaves it empty."""
    _patch_loopback_host_map(monkeypatch, {IP: fake_pad.port})
    await _announce(hass, dhcp_watcher, IP, MAC_A)
    entry_a = await _confirm_card(hass)

    active_form = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry_a.entry_id}
    )
    assert _schema_defaults(active_form) == {CONF_HOST: IP, CONF_PORT: PORT}

    # Pause A via a second pad at IP; Reconfigure now leaves host empty.
    await _announce(hass, dhcp_watcher, IP, MAC_B)
    assert entry_a.data[CONF_ADDRESS_SUSPENDED] is True
    paused_form = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry_a.entry_id}
    )
    assert _schema_defaults(paused_form) == {CONF_PORT: PORT}


async def test_unidentified_manual_entry_pauses_on_ignored_or_changed_mac(
    hass: HomeAssistant,
    dhcp_watcher: Any,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A MAC-less entry pauses on an ignored MAC or any change of observed MAC at its IP."""
    pad_b, pad_c = FakeSomnusPad(), FakeSomnusPad()
    async with (
        TestServer(build_app(pad_b), host=fake_pad.host) as server_b,
        TestServer(build_app(pad_c), host=fake_pad.host) as server_c,
    ):
        routes = {IP: fake_pad.port, Y: server_b.port, Z: server_c.port}
        _patch_loopback_host_map(monkeypatch, routes)

        # 1. Manual entry without prior DHCP observation pauses when an ignored MAC takes its IP.
        await _announce(hass, dhcp_watcher, Y, MAC_B)
        await _ignore_open_card(hass, "Ignored B")
        entry_1 = _created(dict(await _add_manual_pad(hass, IP)))
        assert entry_1.unique_id is None
        routes[IP] = server_b.port
        pad_b.requests.clear()
        await _announce(hass, dhcp_watcher, IP, MAC_B)
        assert entry_1.state is ConfigEntryState.SETUP_RETRY
        assert entry_1.data[CONF_ADDRESS_SUSPENDED] is True
        assert entry_1.unique_id is None
        assert _posts(pad_b) == []
        await hass.config_entries.async_remove(entry_1.entry_id)
        await hass.async_block_till_done()

        # 2. Manual entry created while ignored MAC_B is currently observed at IP gets no MAC,
        # and pauses (instead of adopting) when unknown MAC_C later takes IP.
        entry_2 = _created(dict(await _add_manual_pad(hass, IP)))
        assert entry_2.unique_id is None
        routes[IP] = server_c.port
        pad_c.requests.clear()
        await _announce(hass, dhcp_watcher, IP, MAC_C)
        assert entry_2.state is ConfigEntryState.SETUP_RETRY
        assert entry_2.data[CONF_ADDRESS_SUSPENDED] is True
        assert entry_2.unique_id is None
        assert _posts(pad_c) == []
        await hass.config_entries.async_remove(entry_2.entry_id)
        await hass.async_block_till_done()

        # 3. Two manual entries sharing an endpoint pause when a second MAC appears there.
        dup_host = "192.0.2.83"
        dup_1 = MockConfigEntry(
            domain=DOMAIN,
            title="Dup 1",
            data={CONF_HOST: dup_host, CONF_PORT: PORT},
            options={CONF_ZONE_MODE: "single"},
        )
        dup_2 = MockConfigEntry(
            domain=DOMAIN,
            title="Dup 2",
            data={CONF_HOST: dup_host, CONF_PORT: PORT},
            options={CONF_ZONE_MODE: "single"},
        )
        dup_1.add_to_hass(hass)
        dup_2.add_to_hass(hass)
        await _announce(hass, dhcp_watcher, dup_host, MAC_A)
        assert not dup_1.data.get(CONF_ADDRESS_SUSPENDED)
        assert not dup_2.data.get(CONF_ADDRESS_SUSPENDED)
        await _announce(hass, dhcp_watcher, dup_host, MAC_C)
        assert dup_1.data[CONF_ADDRESS_SUSPENDED] is True
        assert dup_2.data[CONF_ADDRESS_SUSPENDED] is True
        await hass.config_entries.async_remove(dup_1.entry_id)
        await hass.config_entries.async_remove(dup_2.entry_id)
        await hass.async_block_till_done()

        # 4. Manual setup by IP binds the current DHCP MAC and dismisses its card.
        routes[Y] = fake_pad.port
        await _announce(hass, dhcp_watcher, Y, MAC_A)
        assert [card["context"]["unique_id"] for card in _cards(hass)] == [MAC_A]
        entry_ip = _created(dict(await _add_manual_pad(hass, Y)))
        assert entry_ip.unique_id == MAC_A
        assert _cards(hass) == []
