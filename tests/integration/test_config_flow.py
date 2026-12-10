"""Config flow, DHCP discovery, reconfigure, and options flow tests for Somnus."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from aiohttp import TCPConnector, web
from aiohttp.test_utils import TestServer
from homeassistant.config_entries import (
    SOURCE_DHCP,
    SOURCE_IGNORE,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryState,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.somnus import (
    async_has_reserved_endpoint,
    async_reserve_endpoint,
    config_flow,
)
from custom_components.somnus.const import (
    CONF_ADDRESS_SUSPENDED,
    CONF_OBSERVED_MACS,
    CONF_ZONE_MODE,
    DEFAULT_NAME,
    DOMAIN,
    ISSUE_ADDRESS_SUSPENDED,
    LEGACY_ISSUE_DUPLICATE_ENDPOINT,
    address_suspended_issue_id,
)
from custom_components.somnus.somnus_local import (
    PadState,
    Side,
    SideState,
    SomnusClient,
    SomnusConnectionError,
    ZoneMode,
    endpoint_key,
)
from somnus_fake import FakeSomnusPad, build_app
from somnus_fake.pytest_plugin import RunningFakePad

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


async def test_user_flow_success_and_duplicate_abort(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """Manual setup creates entry with no unique ID; duplicate host+port aborts."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: fake_pad.host,
            CONF_PORT: fake_pad.port,
            CONF_ZONE_MODE: ZoneMode.SINGLE.value,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == DEFAULT_NAME
    assert result["data"] == {CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port}
    assert result["options"] == {CONF_ZONE_MODE: ZoneMode.SINGLE.value}
    assert result["result"].unique_id is None

    # Second manual entry with same host and port aborts already_configured.
    result2 = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result2 = await hass.config_entries.flow.async_configure(
        result2["flow_id"],
        {
            CONF_HOST: fake_pad.host,
            CONF_PORT: fake_pad.port,
            CONF_ZONE_MODE: ZoneMode.DUAL.value,
        },
    )
    assert result2["type"] is FlowResultType.ABORT
    assert result2["reason"] == "already_configured"


@pytest.mark.parametrize(
    ("error_case", "expected_errors"),
    [
        ("invalid_host_name", {CONF_HOST: "invalid_ip"}),
        ("invalid_host_scheme", {CONF_HOST: "invalid_ip"}),
        ("invalid_host_port", {CONF_HOST: "invalid_ip"}),
        ("invalid_host_path", {CONF_HOST: "invalid_ip"}),
        ("invalid_host_userinfo", {CONF_HOST: "invalid_ip"}),
        ("invalid_host_fragment", {CONF_HOST: "invalid_ip"}),
        ("invalid_host_empty", {CONF_HOST: "invalid_ip"}),
        ("cannot_connect", {"base": "cannot_connect"}),
        ("not_somnus", {"base": "not_somnus"}),
        ("unknown", {"base": "unknown"}),
    ],
)
async def test_user_flow_errors_and_recovery(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    error_case: str,
    expected_errors: dict[str, str],
) -> None:
    """Each user-flow error shows the right key and recovers to CREATE_ENTRY."""
    invalid_hosts = {
        "invalid_host_name": "somnus.local",
        "invalid_host_scheme": "http://192.0.2.5",
        "invalid_host_port": "192.0.2.5:8080",
        "invalid_host_path": "192.0.2.5/x?",
        "invalid_host_userinfo": "user@192.0.2.5",
        "invalid_host_fragment": "192.0.2.5#frag",
        "invalid_host_empty": "   ",
    }

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM

    if error_case in invalid_hosts:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: invalid_hosts[error_case],
                CONF_PORT: fake_pad.port,
                CONF_ZONE_MODE: ZoneMode.SINGLE.value,
            },
        )
    elif error_case == "cannot_connect":
        closed_srv = TestServer(web.Application(), host="127.0.0.1")
        await closed_srv.start_server()
        closed_port = closed_srv.port
        await closed_srv.close()
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_HOST: "127.0.0.1",
                CONF_PORT: closed_port,
                CONF_ZONE_MODE: ZoneMode.SINGLE.value,
            },
        )
    elif error_case == "not_somnus":
        other = TestServer(web.Application(), host="127.0.0.1")
        await other.start_server()
        try:
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {
                    CONF_HOST: "127.0.0.1",
                    CONF_PORT: other.port,
                    CONF_ZONE_MODE: ZoneMode.SINGLE.value,
                },
            )
        finally:
            await other.close()
    else:
        with patch(
            "custom_components.somnus.config_flow.SomnusClient.get_state",
            side_effect=RuntimeError("boom"),
        ):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {
                    CONF_HOST: fake_pad.host,
                    CONF_PORT: fake_pad.port,
                    CONF_ZONE_MODE: ZoneMode.SINGLE.value,
                },
            )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == expected_errors

    # Recover by submitting the running fake pad -> CREATE_ENTRY
    recovered = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: fake_pad.host,
            CONF_PORT: fake_pad.port,
            CONF_ZONE_MODE: ZoneMode.SINGLE.value,
        },
    )
    assert recovered["type"] is FlowResultType.CREATE_ENTRY
    assert recovered["data"] == {CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port}
    assert recovered["options"] == {CONF_ZONE_MODE: ZoneMode.SINGLE.value}


async def test_dhcp_discovery_probe_succeeds_and_updates_ip(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """DHCP discovery with default port probe, confirm, and IP update."""
    discovery = DhcpServiceInfo(
        ip=fake_pad.host,
        hostname="somnuslabsleeppad",
        macaddress="ccba97aabb84",
    )
    with patch("custom_components.somnus.config_flow.DEFAULT_PORT", fake_pad.port):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_DHCP}, data=discovery
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "discovery_confirm"
        # Port was probed successfully so only zone_mode is shown
        schema_keys = {str(k) for k in result["data_schema"].schema}
        assert schema_keys == {CONF_ZONE_MODE}

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_ZONE_MODE: ZoneMode.SINGLE.value},
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.unique_id == "cc:ba:97:aa:bb:84"
    assert entry.data == {CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port}
    assert entry.options == {CONF_ZONE_MODE: ZoneMode.SINGLE.value}

    # Second discovery of same MAC with a new IP updates entry host and aborts.
    # Use a second fake pad on 127.0.0.1 with an existing entry pointing at a stale IP
    # so the reload triggered by the IP update connects cleanly to 127.0.0.1.
    hass.config_entries.async_update_entry(
        entry, data={CONF_HOST: "192.0.2.10", CONF_PORT: fake_pad.port}
    )
    discovery_new_ip = DhcpServiceInfo(
        ip=fake_pad.host,
        hostname="somnuslabsleeppad",
        macaddress="ccba97aabb84",
    )
    result2 = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=discovery_new_ip
    )
    await hass.async_block_till_done()
    assert result2["type"] is FlowResultType.ABORT
    assert result2["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == fake_pad.host


async def test_dhcp_discovery_probe_fails_shows_port(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """When port 8080 probe fails, discovery_confirm shows port and re-probes."""
    discovery = DhcpServiceInfo(
        ip=fake_pad.host,
        hostname="somnuslabsleeppad",
        macaddress="ccba97aabb84",
    )
    # Use a closed port as default probe port so the initial probe fails reliably.
    app = web.Application()
    temp_srv = TestServer(app, host="127.0.0.1")
    await temp_srv.start_server()
    closed_port = temp_srv.port
    await temp_srv.close()

    with patch("custom_components.somnus.config_flow.DEFAULT_PORT", closed_port):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_DHCP}, data=discovery
        )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discovery_confirm"
    schema_keys = {str(k) for k in result["data_schema"].schema}
    assert schema_keys == {CONF_PORT, CONF_ZONE_MODE}

    # Submitting closed port shows cannot_connect
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PORT: closed_port, CONF_ZONE_MODE: ZoneMode.DUAL.value},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}

    # Submitting fake_pad's actual port succeeds
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PORT: fake_pad.port, CONF_ZONE_MODE: ZoneMode.DUAL.value},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "cc:ba:97:aa:bb:84"
    assert result["data"][CONF_PORT] == fake_pad.port
    assert result["options"] == {CONF_ZONE_MODE: ZoneMode.DUAL.value}


async def test_dhcp_adopts_manual_entry_by_ip(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """DHCP discovery matching a manual entry's IP assigns its unique ID."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=DEFAULT_NAME,
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
        unique_id=None,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    discovery = DhcpServiceInfo(
        ip=fake_pad.host,
        hostname="somnuslabsleeppad",
        macaddress="ccba97aabb84",
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=discovery
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.unique_id == "cc:ba:97:aa:bb:84"

    device_reg = dr.async_get(hass)
    device = device_reg.async_get_device_by_identifier((DOMAIN, entry.entry_id), entry.entry_id)
    assert device is not None
    assert (dr.CONNECTION_NETWORK_MAC, "cc:ba:97:aa:bb:84") in device.connections


async def test_dhcp_confirm_adopts_manual_entry_created_while_card_open(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """Manual setup with an open card binds the MAC and dismisses the card."""
    discovery = DhcpServiceInfo(
        ip=fake_pad.host,
        hostname="somnuslabsleeppad",
        macaddress="ccba97aabb84",
    )
    disc = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=discovery
    )
    assert disc["type"] is FlowResultType.FORM
    assert disc["step_id"] == "discovery_confirm"

    user = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    user = await hass.config_entries.flow.async_configure(
        user["flow_id"],
        {
            CONF_HOST: fake_pad.host,
            CONF_PORT: fake_pad.port,
            CONF_ZONE_MODE: ZoneMode.SINGLE.value,
        },
    )
    assert user["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    with pytest.raises(UnknownFlow):
        await hass.config_entries.flow.async_configure(
            disc["flow_id"],
            {CONF_PORT: fake_pad.port, CONF_ZONE_MODE: ZoneMode.SINGLE.value},
        )

    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 1
    assert entries[0].unique_id == "cc:ba:97:aa:bb:84"


async def test_dhcp_second_packet_aborts_already_in_progress_with_string(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """Second DHCP packet for an open flow aborts already_in_progress with a translation."""
    discovery = DhcpServiceInfo(
        ip=fake_pad.host,
        hostname="somnuslabsleeppad",
        macaddress="ccba97aabb84",
    )
    first = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=discovery
    )
    assert first["type"] is FlowResultType.FORM

    second = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=discovery
    )
    assert second["type"] is FlowResultType.ABORT
    assert second["reason"] == "already_in_progress"

    strings_path = (
        Path(__file__).resolve().parents[2] / "custom_components" / "somnus" / "strings.json"
    )
    strings = json.loads(strings_path.read_text(encoding="utf-8"))
    assert "already_in_progress" in strings["config"]["abort"]


async def test_reconfigure_flow_success_failure_and_conflict(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """Reconfigure validates new host/port, reloads on success, keeps old on failure."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=DEFAULT_NAME,
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # Second entry to test duplicate conflict during reconfigure
    other_entry = MockConfigEntry(
        domain=DOMAIN,
        title=DEFAULT_NAME,
        data={CONF_HOST: "127.0.0.9", CONF_PORT: 9999},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    other_entry.add_to_hass(hass)

    # Start reconfigure while fake is stopped -> cannot_connect, old data unchanged
    await fake_pad.stop()
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    # Invalid host in reconfigure shows field error and keeps old data
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: "http://192.0.2.5", CONF_PORT: fake_pad.port},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_HOST: "invalid_ip"}
    assert entry.data == {CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.data == {CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port}

    # Start reconfigure to a second fake pad on a new port -> succeeds
    pad2 = FakeSomnusPad()
    srv2 = TestServer(build_app(pad2), host="127.0.0.1")
    await srv2.start_server()
    try:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: "127.0.0.1", CONF_PORT: srv2.port},
        )
        await hass.async_block_till_done()
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "reconfigure_successful"
        assert entry.data == {CONF_HOST: "127.0.0.1", CONF_PORT: srv2.port}
    finally:
        await srv2.close()

    # Reconfiguring to another entry's host+port aborts already_configured
    result_dup = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    )
    result_dup = await hass.config_entries.flow.async_configure(
        result_dup["flow_id"],
        {CONF_HOST: "127.0.0.9", CONF_PORT: 9999},
    )
    assert result_dup["type"] is FlowResultType.ABORT
    assert result_dup["reason"] == "already_configured"


async def test_options_flow_dual_to_single_and_back(
    hass: HomeAssistant, fake_pad: RunningFakePad
) -> None:
    """Switching dual->single removes zone-2 entities; back recreates same unique IDs."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=DEFAULT_NAME,
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.DUAL.value},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    entity_reg = er.async_get(hass)
    dual_uids = {e.unique_id for e in er.async_entries_for_config_entry(entity_reg, entry.entry_id)}
    assert len(dual_uids) == 7

    # Switch to single via options flow
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY

    single_uids = {
        e.unique_id for e in er.async_entries_for_config_entry(entity_reg, entry.entry_id)
    }
    assert len(single_uids) == 4
    assert all("side1" not in uid for uid in single_uids)

    # Switch back to dual -> exact same 7 unique IDs restored
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_ZONE_MODE: ZoneMode.DUAL.value},
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY

    restored_uids = {
        e.unique_id for e in er.async_entries_for_config_entry(entity_reg, entry.entry_id)
    }
    assert restored_uids == dual_uids


async def test_concurrent_dhcp_confirm_finishes_before_manual(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manual waits in validation while DHCP confirm creates entry -> manual aborts, 1 entry."""
    discovered = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_DHCP},
        data=DhcpServiceInfo(
            ip=fake_pad.host, hostname="somnuslabsleeppad", macaddress="ccba97aabb84"
        ),
    )
    manual = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})

    first_paused = asyncio.Event()
    release_first = asyncio.Event()
    real_validate = config_flow._async_validate_pad

    async def _delayed_first(h: HomeAssistant, host: str, port: int) -> str | None:
        result = await real_validate(h, host, port)
        if not first_paused.is_set():
            first_paused.set()
            await asyncio.wait_for(release_first.wait(), 5)
        return result

    monkeypatch.setattr(config_flow, "_async_validate_pad", _delayed_first)
    submit = {CONF_PORT: fake_pad.port, CONF_ZONE_MODE: ZoneMode.SINGLE.value}
    manual_task = asyncio.create_task(
        hass.config_entries.flow.async_configure(
            manual["flow_id"], {**submit, CONF_HOST: fake_pad.host}
        )
    )
    await asyncio.wait_for(first_paused.wait(), 5)
    try:
        card_result = await hass.config_entries.flow.async_configure(discovered["flow_id"], submit)
    finally:
        release_first.set()
    manual_result = await manual_task
    await hass.async_block_till_done()

    assert card_result["type"] is FlowResultType.CREATE_ENTRY
    assert manual_result["type"] is FlowResultType.ABORT
    assert manual_result["reason"] == "already_configured"
    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 1
    assert entries[0].unique_id == "cc:ba:97:aa:bb:84"


async def test_concurrent_manual_finishes_before_dhcp_confirm(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DHCP confirm awaits validation while manual creates entry -> confirm adopts & aborts."""
    discovered = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_DHCP},
        data=DhcpServiceInfo(
            ip=fake_pad.host, hostname="somnuslabsleeppad", macaddress="ccba97aabb84"
        ),
    )
    manual = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})

    first_paused = asyncio.Event()
    release_first = asyncio.Event()
    real_validate = config_flow._async_validate_pad

    async def _delayed_first(h: HomeAssistant, host: str, port: int) -> str | None:
        result = await real_validate(h, host, port)
        if not first_paused.is_set():
            first_paused.set()
            await asyncio.wait_for(release_first.wait(), 5)
        return result

    monkeypatch.setattr(config_flow, "_async_validate_pad", _delayed_first)
    submit = {CONF_PORT: fake_pad.port, CONF_ZONE_MODE: ZoneMode.SINGLE.value}
    card_task = asyncio.create_task(
        hass.config_entries.flow.async_configure(discovered["flow_id"], submit)
    )
    await asyncio.wait_for(first_paused.wait(), 5)
    try:
        manual_result = await hass.config_entries.flow.async_configure(
            manual["flow_id"], {**submit, CONF_HOST: fake_pad.host}
        )
    finally:
        release_first.set()
    card_result = await card_task
    await hass.async_block_till_done()

    assert manual_result["type"] is FlowResultType.CREATE_ENTRY
    assert card_result["type"] is FlowResultType.ABORT
    assert card_result["reason"] == "already_configured"
    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 1
    assert entries[0].unique_id == "cc:ba:97:aa:bb:84"


async def test_two_concurrent_manual_submissions_create_one_entry(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two overlapping manual setup submissions create one entry and abort the second."""
    flow_a = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    flow_b = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})

    both_validating = asyncio.Event()
    release = asyncio.Event()
    in_validation = 0
    real_validate = config_flow._async_validate_pad

    async def _barrier_validate(h: HomeAssistant, host: str, port: int) -> str | None:
        nonlocal in_validation
        result = await real_validate(h, host, port)
        in_validation += 1
        if in_validation == 2:
            both_validating.set()
        await asyncio.wait_for(release.wait(), 5)
        return result

    monkeypatch.setattr(config_flow, "_async_validate_pad", _barrier_validate)
    payload = {
        CONF_HOST: fake_pad.host,
        CONF_PORT: fake_pad.port,
        CONF_ZONE_MODE: ZoneMode.SINGLE.value,
    }
    task_a = asyncio.create_task(
        hass.config_entries.flow.async_configure(flow_a["flow_id"], payload)
    )
    task_b = asyncio.create_task(
        hass.config_entries.flow.async_configure(flow_b["flow_id"], payload)
    )
    await asyncio.wait_for(both_validating.wait(), 5)
    release.set()
    res_a, res_b = await asyncio.gather(task_a, task_b)
    await hass.async_block_till_done()

    types = sorted(str(r["type"]) for r in (res_a, res_b))
    assert types == [str(FlowResultType.ABORT), str(FlowResultType.CREATE_ENTRY)]
    aborted = res_a if res_a["type"] is FlowResultType.ABORT else res_b
    assert aborted["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_concurrent_reconfigure_conflict_aborts(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconfigure rechecks host/port after validation and aborts if claimed concurrently."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=DEFAULT_NAME,
        data={CONF_HOST: "127.0.0.2", CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    entry.add_to_hass(hass)

    reconf = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    paused = asyncio.Event()
    release = asyncio.Event()
    real_validate = config_flow._async_validate_pad

    async def _slow_validate(h: HomeAssistant, host: str, port: int) -> str | None:
        result = await real_validate(h, host, port)
        paused.set()
        await asyncio.wait_for(release.wait(), 5)
        return result

    monkeypatch.setattr(config_flow, "_async_validate_pad", _slow_validate)
    reconf_task = asyncio.create_task(
        hass.config_entries.flow.async_configure(
            reconf["flow_id"], {CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port}
        )
    )
    await asyncio.wait_for(paused.wait(), 5)
    try:
        # Another entry claims fake_pad's host:port while reconfigure is awaiting validation.
        rival = MockConfigEntry(
            domain=DOMAIN,
            title=DEFAULT_NAME,
            data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
            options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
        )
        rival.add_to_hass(hass)
    finally:
        release.set()

    result = await reconf_task
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "127.0.0.2"


async def test_bracketed_ipv6_stored_entry_and_new_submission(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stored bracketed IPv6 entries set up cleanly and new submissions normalize to bare."""
    sample_state = PadState(
        zones={
            Side.ZONE_1: SideState(False, 20.0, 19.5, False),
            Side.ZONE_2: SideState(False, 20.0, 19.5, False),
        },
        error=False,
    )
    requested_urls: list[str] = []

    async def _fake_request(
        self: SomnusClient,
        method: str,
        path: str,
        *,
        payload: dict[str, object] | None = None,
    ) -> PadState:
        requested_urls.append(f"{method} {self._base_url.with_path(path)}")
        return sample_state

    monkeypatch.setattr(SomnusClient, "_request", _fake_request)

    # Legacy stored entry retaining bracketed "[::1]" sets up cleanly.
    stored = MockConfigEntry(
        domain=DOMAIN,
        title=DEFAULT_NAME,
        data={CONF_HOST: "[::1]", CONF_PORT: 8080},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    stored.add_to_hass(hass)
    assert await hass.config_entries.async_setup(stored.entry_id)
    await hass.async_block_till_done()
    assert stored.runtime_data.client.host == "::1"
    assert requested_urls[-1] == "GET http://[::1]:8080/api/state"

    # Duplicate check matches bare "::1" against stored "[::1]".
    dup = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    dup = await hass.config_entries.flow.async_configure(
        dup["flow_id"],
        {CONF_HOST: "::1", CONF_PORT: 8080, CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    assert dup["type"] is FlowResultType.ABORT
    assert dup["reason"] == "already_configured"

    # Remove stored entry and submit bracketed "[::1]" through the user flow.
    await hass.config_entries.async_remove(stored.entry_id)
    await hass.async_block_till_done()

    fresh = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    fresh = await hass.config_entries.flow.async_configure(
        fresh["flow_id"],
        {CONF_HOST: "[::1]", CONF_PORT: 8080, CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    await hass.async_block_till_done()
    assert fresh["type"] is FlowResultType.CREATE_ENTRY
    assert fresh["data"] == {CONF_HOST: "::1", CONF_PORT: 8080}

    # Reconfigure with a bracketed IPv6 literal normalizes to bare IPv6 and reloads cleanly.
    entry = fresh["result"]
    reconf = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    reconf = await hass.config_entries.flow.async_configure(
        reconf["flow_id"],
        {CONF_HOST: "[2001:db8::1]", CONF_PORT: 8081},
    )
    await hass.async_block_till_done()
    assert reconf["type"] is FlowResultType.ABORT
    assert reconf["reason"] == "reconfigure_successful"
    assert entry.data == {CONF_HOST: "2001:db8::1", CONF_PORT: 8081}
    assert requested_urls[-1] == "GET http://[2001:db8::1]:8081/api/state"


async def _run_setup_path(
    hass: HomeAssistant,
    path: str,
    *,
    host: str,
    port: int,
    mac_hex: str,
    placeholder_host: str,
) -> dict[str, object]:
    """Execute one setup or update path targeting host:port and return its flow result."""
    if path == "user":
        form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        return dict(
            await hass.config_entries.flow.async_configure(
                form["flow_id"],
                {CONF_HOST: host, CONF_PORT: port, CONF_ZONE_MODE: ZoneMode.SINGLE.value},
            )
        )
    if path == "dhcp":
        info = DhcpServiceInfo(ip=host, hostname="somnuslabsleeppad", macaddress=mac_hex)
        res = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_DHCP}, data=info
        )
        if res["type"] is FlowResultType.FORM:
            payload: dict[str, object] = {CONF_ZONE_MODE: ZoneMode.SINGLE.value}
            if CONF_PORT in {str(k) for k in res["data_schema"].schema}:
                payload[CONF_PORT] = port
            res = await hass.config_entries.flow.async_configure(res["flow_id"], payload)
        return dict(res)
    if path == "reconfigure":
        entry = MockConfigEntry(
            domain=DOMAIN,
            title=f"Reconf {placeholder_host}",
            data={CONF_HOST: placeholder_host, CONF_PORT: port},
            options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
        )
        entry.add_to_hass(hass)
        form = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        return dict(
            await hass.config_entries.flow.async_configure(
                form["flow_id"], {CONF_HOST: host, CONF_PORT: port}
            )
        )
    if path == "dhcp_move":
        formatted_mac = ":".join(mac_hex[i : i + 2] for i in range(0, 12, 2))
        entry = MockConfigEntry(
            domain=DOMAIN,
            title=f"Known {formatted_mac}",
            unique_id=formatted_mac,
            data={CONF_HOST: placeholder_host, CONF_PORT: port},
            options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
        )
        entry.add_to_hass(hass)
        info = DhcpServiceInfo(ip=host, hostname="somnuslabsleeppad", macaddress=mac_hex)
        return dict(
            await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_DHCP}, data=info
            )
        )
    raise AssertionError(f"Unknown setup path: {path}")


@pytest.mark.parametrize(
    ("first_path", "second_path"),
    [
        (first, second)
        for first in ("user", "dhcp", "reconfigure", "dhcp_move")
        for second in ("user", "dhcp", "reconfigure", "dhcp_move")
    ],
)
async def test_every_setup_path_pair_leaves_single_controller(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    first_path: str,
    second_path: str,
) -> None:
    """Every ordered pair of setup/update paths leaves one controller on the endpoint."""
    with patch("custom_components.somnus.config_flow.DEFAULT_PORT", fake_pad.port):
        first = await _run_setup_path(
            hass,
            first_path,
            host=fake_pad.host,
            port=fake_pad.port,
            mac_hex="ccba97aabb01",
            placeholder_host="192.0.2.11",
        )
        await hass.async_block_till_done()
        if first_path in ("user", "dhcp"):
            assert first["type"] is FlowResultType.CREATE_ENTRY
        elif first_path == "reconfigure":
            assert (first["type"], first["reason"]) == (
                FlowResultType.ABORT,
                "reconfigure_successful",
            )
        else:
            assert (first["type"], first["reason"]) == (FlowResultType.ABORT, "already_configured")

        second = await _run_setup_path(
            hass,
            second_path,
            host=fake_pad.host,
            port=fake_pad.port,
            mac_hex="ccba97aabb02",
            placeholder_host="192.0.2.22",
        )
        await hass.async_block_till_done()

    pauses = second_path == "dhcp_move" or (
        first_path in ("dhcp", "dhcp_move") and second_path == "dhcp"
    )
    target = endpoint_key(fake_pad.host, fake_pad.port)
    active_owners = [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if not entry.data.get(CONF_ADDRESS_SUSPENDED)
        and endpoint_key(str(entry.data[CONF_HOST]), int(entry.data[CONF_PORT])) == target
    ]
    assert second["type"] is FlowResultType.ABORT
    assert second["reason"] == "already_configured"
    if pauses:
        # DHCP pauses every involved entry and never offers a card for an occupied address.
        assert active_owners == []
        suspended = [
            entry
            for entry in hass.config_entries.async_entries(DOMAIN)
            if entry.data.get(CONF_ADDRESS_SUSPENDED)
        ]
        assert suspended
        issue_reg = ir.async_get(hass)
        for entry in suspended:
            issue = issue_reg.async_get_issue(DOMAIN, address_suspended_issue_id(entry.entry_id))
            assert issue is not None
            assert issue.is_fixable is True
            assert issue.translation_key == ISSUE_ADDRESS_SUSPENDED
        return
    assert len(active_owners) == 1
    if first_path in ("user", "reconfigure") and second_path == "dhcp":
        assert active_owners[0].unique_id == "cc:ba:97:aa:bb:02"


@pytest.mark.parametrize(
    ("first_spelling", "second_spelling", "canonical_host"),
    [
        ("[0:0:0:0:0:0:0:1]", "::1", "::1"),
        ("::1", "[0:0:0:0:0:0:0:1]", "::1"),
        ("[2001:0DB8:0000:0000::0001]", "2001:db8::1", "2001:db8::1"),
        ("[FE80:0::1%eth0]", "fe80::1%eth0", "fe80::1%eth0"),
        ("::ffff:192.0.2.30", "192.0.2.30", "192.0.2.30"),
        ("192.0.2.30", "[::ffff:c000:21e]", "192.0.2.30"),
    ],
)
async def test_equivalent_ip_spellings_prevent_duplicates_and_store_canonical(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    first_spelling: str,
    second_spelling: str,
    canonical_host: str,
) -> None:
    """Equivalent IP spellings normalize to one canonical key and never create duplicates."""
    sample_state = PadState(
        zones={
            Side.ZONE_1: SideState(True, 20.0, 20.0, False),
            Side.ZONE_2: SideState(True, 20.0, 20.0, False),
        },
        error=False,
    )
    requested_urls: list[str] = []

    async def _fake_get_state(self: SomnusClient) -> PadState:
        requested_urls.append(str(self._base_url))
        return sample_state

    monkeypatch.setattr(SomnusClient, "get_state", _fake_get_state)

    first = await _run_setup_path(
        hass,
        "user",
        host=first_spelling,
        port=8080,
        mac_hex="ccba97aabb11",
        placeholder_host="192.0.2.31",
    )
    await hass.async_block_till_done()
    assert first["type"] is FlowResultType.CREATE_ENTRY
    assert first["data"] == {CONF_HOST: canonical_host, CONF_PORT: 8080}

    second = await _run_setup_path(
        hass,
        "user",
        host=second_spelling,
        port=8080,
        mac_hex="ccba97aabb12",
        placeholder_host="192.0.2.32",
    )
    assert second["type"] is FlowResultType.ABORT
    assert second["reason"] == "already_configured"

    reconf = await _run_setup_path(
        hass,
        "reconfigure",
        host=second_spelling,
        port=8080,
        mac_hex="ccba97aabb13",
        placeholder_host="192.0.2.33",
    )
    assert reconf["type"] is FlowResultType.ABORT
    assert reconf["reason"] == "already_configured"
    assert len(set(requested_urls)) == 1

    # Also verify a legacy stored entry retaining an uncanonical spelling blocks the alternate form.
    for entry in list(hass.config_entries.async_entries(DOMAIN)):
        await hass.config_entries.async_remove(entry.entry_id)
    legacy = MockConfigEntry(
        domain=DOMAIN,
        title=DEFAULT_NAME,
        data={CONF_HOST: first_spelling, CONF_PORT: 8080},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    legacy.add_to_hass(hass)
    dup_against_legacy = await _run_setup_path(
        hass,
        "user",
        host=second_spelling,
        port=8080,
        mac_hex="ccba97aabb14",
        placeholder_host="192.0.2.34",
    )
    assert dup_against_legacy["type"] is FlowResultType.ABORT
    assert dup_against_legacy["reason"] == "already_configured"


async def test_dhcp_known_mac_displaces_manual_entry_and_clears_on_removal(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Known MAC moving onto a manual entry's IP moves A, suspends B, and clears on removal."""
    # Complexity: linear scenario assertions (radon counts each assert); cognitive stays low.
    real_get_state = SomnusClient.get_state

    async def _get_state(self: SomnusClient) -> PadState:
        if self.host == "192.0.2.10":
            raise SomnusConnectionError("Old pad IP is unreachable")
        return await real_get_state(self)

    monkeypatch.setattr(SomnusClient, "get_state", _get_state)

    mac = "cc:ba:97:aa:bb:84"
    known = MockConfigEntry(
        domain=DOMAIN,
        title="Master Bed",
        unique_id=mac,
        data={CONF_HOST: "192.0.2.10", CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    known.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(known.entry_id)
    assert known.state is ConfigEntryState.SETUP_RETRY

    manual_form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    manual_res = await hass.config_entries.flow.async_configure(
        manual_form["flow_id"],
        {
            CONF_HOST: fake_pad.host,
            CONF_PORT: fake_pad.port,
            CONF_ZONE_MODE: ZoneMode.SINGLE.value,
        },
    )
    await hass.async_block_till_done()
    assert manual_res["type"] is FlowResultType.CREATE_ENTRY
    manual_entry = manual_res["result"]
    assert manual_entry.state is ConfigEntryState.LOADED

    manual_climate = next(
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), manual_entry.entry_id)
        if e.domain == "climate"
    )

    dhcp_res = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_DHCP},
        data=DhcpServiceInfo(
            ip=fake_pad.host,
            hostname="somnuslabsleeppad",
            macaddress="ccba97aabb84",
        ),
    )
    await hass.async_block_till_done()
    assert dhcp_res["type"] is FlowResultType.ABORT
    assert dhcp_res["reason"] == "already_configured"

    # DHCP pauses both entries when a known MAC appears at another entry's address.
    assert known.data[CONF_HOST] == "192.0.2.10"
    assert known.data.get(CONF_ADDRESS_SUSPENDED) is True
    assert known.state is ConfigEntryState.SETUP_RETRY
    assert manual_entry.data.get(CONF_ADDRESS_SUSPENDED) is True
    assert manual_entry.state is ConfigEntryState.SETUP_RETRY

    # Suspended manual entry cannot write to fake_pad.
    fake_pad.pad.requests.clear()
    await hass.services.async_call(
        "climate", "turn_on", {"entity_id": manual_climate}, blocking=True
    )
    assert [r for r in fake_pad.pad.requests if r.method == "POST"] == []

    # Fixable Repairs issues are created for both paused entries and format in all three languages.
    issue_reg = ir.async_get(hass)
    issue_id = address_suspended_issue_id(manual_entry.entry_id)
    issue = issue_reg.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.is_persistent is False
    assert issue.is_fixable is True
    assert issue.severity is ir.IssueSeverity.ERROR
    assert issue.translation_key == ISSUE_ADDRESS_SUSPENDED
    assert issue.translation_placeholders == {"entry": DEFAULT_NAME}
    assert issue_reg.async_get_issue(DOMAIN, address_suspended_issue_id(known.entry_id)) is not None

    _assert_issue_translations(
        ISSUE_ADDRESS_SUSPENDED,
        {"entry": DEFAULT_NAME, "last_seen_host": fake_pad.host},
        forbid_delete=False,
    )

    # Deleting the paused manual entry deletes its issue; known stays paused until owner acts.
    await hass.config_entries.async_remove(manual_entry.entry_id)
    await hass.async_block_till_done()
    assert issue_reg.async_get_issue(DOMAIN, issue_id) is None
    assert known.state is ConfigEntryState.SETUP_RETRY

    # Owner reconfigures known to fake_pad.host to resume it.
    reconf = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": known.entry_id}
    )
    resumed = await hass.config_entries.flow.async_configure(
        reconf["flow_id"], {CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port}
    )
    await hass.async_block_till_done()
    assert (resumed["type"], resumed["reason"]) == (FlowResultType.ABORT, "reconfigure_successful")
    assert known.data[CONF_HOST] == fake_pad.host
    assert known.state is ConfigEntryState.LOADED


async def test_dhcp_ignored_mac_aborts_without_suspending_or_repair(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
) -> None:
    """An ignored MAC at a MAC-less entry pauses it without repairing the ignore entry."""
    mac = "cc:ba:97:aa:bb:99"
    ignored = MockConfigEntry(
        domain=DOMAIN,
        title="Ignored Pad",
        source=SOURCE_IGNORE,
        unique_id=mac,
        data={},
    )
    ignored.add_to_hass(hass)

    manual = await _run_setup_path(
        hass,
        "user",
        host=fake_pad.host,
        port=fake_pad.port,
        mac_hex="ccba97aabb99",
        placeholder_host="192.0.2.50",
    )
    await hass.async_block_till_done()
    assert manual["type"] is FlowResultType.CREATE_ENTRY
    manual_entry = manual["result"]

    with patch("custom_components.somnus.config_flow.DEFAULT_PORT", fake_pad.port):
        dhcp_res = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_DHCP},
            data=DhcpServiceInfo(
                ip=fake_pad.host,
                hostname="somnuslabsleeppad",
                macaddress="ccba97aabb99",
            ),
        )
    await hass.async_block_till_done()
    assert dhcp_res["type"] is FlowResultType.ABORT
    assert dhcp_res["reason"] == "already_configured"
    assert manual_entry.data.get(CONF_ADDRESS_SUSPENDED) is True
    assert manual_entry.state is ConfigEntryState.SETUP_RETRY
    assert manual_entry.unique_id is None
    issue_reg = ir.async_get(hass)
    assert issue_reg.async_get_issue(DOMAIN, address_suspended_issue_id(ignored.entry_id)) is None
    assert (
        issue_reg.async_get_issue(DOMAIN, address_suspended_issue_id(manual_entry.entry_id))
        is not None
    )


async def test_unparseable_stored_host_skipped_and_logged_once(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unparseable stored host never blocks unrelated setup and logs once."""
    broken = MockConfigEntry(
        domain=DOMAIN,
        title="Broken Legacy Pad",
        data={CONF_HOST: "pad.local/path", CONF_PORT: 8080},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    broken.add_to_hass(hass)

    with caplog.at_level("WARNING", logger="custom_components.somnus"):
        created = await _run_setup_path(
            hass,
            "user",
            host=fake_pad.host,
            port=fake_pad.port,
            mac_hex="ccba97aabb84",
            placeholder_host="192.0.2.40",
        )
        await hass.async_block_till_done()
        assert created["type"] is FlowResultType.CREATE_ENTRY

        # Manual-entry adoption via DHCP also skips the unparseable entry and adopts the valid one.
        adopted = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_DHCP},
            data=DhcpServiceInfo(
                ip=fake_pad.host,
                hostname="somnuslabsleeppad",
                macaddress="ccba97aabb84",
            ),
        )
        await hass.async_block_till_done()
        assert adopted["type"] is FlowResultType.ABORT
        assert adopted["reason"] == "already_configured"
        assert created["result"].unique_id == "cc:ba:97:aa:bb:84"

        # A second unrelated check still does not repeat the warning.
        dup = await _run_setup_path(
            hass,
            "user",
            host=fake_pad.host,
            port=fake_pad.port,
            mac_hex="ccba97aabb85",
            placeholder_host="192.0.2.41",
        )
        assert dup["type"] is FlowResultType.ABORT
        assert dup["reason"] == "already_configured"

    warnings = [
        record
        for record in caplog.records
        if "invalid IP endpoint" in record.getMessage() and broken.entry_id in record.getMessage()
    ]
    assert len(warnings) == 1

    # Owner can still repair the malformed entry through reconfigure.
    pad2 = FakeSomnusPad()
    async with TestServer(build_app(pad2), host="127.0.0.1") as srv2:
        reconf_form = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_RECONFIGURE, "entry_id": broken.entry_id},
        )
        reconf_res = await hass.config_entries.flow.async_configure(
            reconf_form["flow_id"],
            {CONF_HOST: "127.0.0.1", CONF_PORT: srv2.port},
        )
        await hass.async_block_till_done()
        assert reconf_res["type"] is FlowResultType.ABORT
        assert reconf_res["reason"] == "reconfigure_successful"
        assert broken.data == {
            CONF_HOST: "127.0.0.1",
            CONF_PORT: srv2.port,
            CONF_OBSERVED_MACS: {"127.0.0.1": "cc:ba:97:aa:bb:84"},
        }


async def test_dhcp_unseen_mac_on_custom_port_pauses_owner_until_replaced(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
) -> None:
    """An unseen DHCP MAC pauses a conflicting owner; replacing it accepts a custom port."""
    owner = MockConfigEntry(
        domain=DOMAIN,
        title="Existing MAC Pad",
        unique_id="aa:bb:cc:dd:ee:01",
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    owner.add_to_hass(hass)
    assert await hass.config_entries.async_setup(owner.entry_id)
    await hass.async_block_till_done()

    # Probe fails on a closed default port so discovery_confirm asks for the port.
    temp_srv = TestServer(web.Application(), host="127.0.0.1")
    await temp_srv.start_server()
    closed_port = temp_srv.port
    await temp_srv.close()

    with patch("custom_components.somnus.config_flow.DEFAULT_PORT", closed_port):
        disc = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_DHCP},
            data=DhcpServiceInfo(
                ip=fake_pad.host,
                hostname="somnuslabsleeppad",
                macaddress="aabbccddee02",
            ),
        )
    await hass.async_block_till_done()
    assert (disc["type"], disc["reason"]) == (FlowResultType.ABORT, "already_configured")
    assert owner.data.get(CONF_ADDRESS_SUSPENDED) is True
    assert owner.state is ConfigEntryState.SETUP_RETRY

    # Owner removes the paused entry, then a fresh DHCP observation offers the custom-port card.
    await hass.config_entries.async_remove(owner.entry_id)
    await hass.async_block_till_done()
    with patch("custom_components.somnus.config_flow.DEFAULT_PORT", closed_port):
        card = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_DHCP},
            data=DhcpServiceInfo(
                ip=fake_pad.host,
                hostname="somnuslabsleeppad",
                macaddress="aabbccddee02",
            ),
        )
    assert card["type"] is FlowResultType.FORM
    assert card["step_id"] == "discovery_confirm"
    done = await hass.config_entries.flow.async_configure(
        card["flow_id"],
        {CONF_PORT: fake_pad.port, CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    await hass.async_block_till_done()
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert done["result"].unique_id == "aa:bb:cc:dd:ee:02"
    loaded = [
        e for e in hass.config_entries.async_entries(DOMAIN) if e.state is ConfigEntryState.LOADED
    ]
    assert loaded == [done["result"]]


def _climate_entity_id(hass: HomeAssistant, entry_id: str) -> str:
    """Return the climate entity_id registered for a config entry."""
    return next(
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
        if e.domain == "climate"
    )


def _assert_issue_translations(
    issue_key: str,
    placeholders: dict[str, str],
    *,
    forbid_delete: bool,
) -> None:
    """Verify issue title and description format cleanly across en, de, and sv."""
    comp_dir = Path(__file__).resolve().parents[2] / "custom_components" / "somnus"
    for rel in (
        "strings.json",
        "translations/en.json",
        "translations/de.json",
        "translations/sv.json",
    ):
        payload = json.loads((comp_dir / rel).read_text(encoding="utf-8"))
        issue_strings = payload["issues"][issue_key]
        title = issue_strings["title"].format(**placeholders)
        description = issue_strings.get("description")
        if description is None:
            description = issue_strings["fix_flow"]["step"]["init"]["description"]
        desc = description.format(**placeholders)
        if "host" in placeholders:
            assert placeholders["host"] in title
        if "entry" in placeholders:
            assert placeholders["entry"] in title
            assert placeholders["entry"] in desc
        if "fix_flow" in issue_strings and "last_seen_host" in placeholders:
            option = issue_strings["fix_flow"]["step"]["init"]["menu_options"]["use_last_seen"]
            assert placeholders["last_seen_host"] in option.format(**placeholders)
        if forbid_delete:
            for word in ("delete", "lösche", "ta bort"):
                assert word not in desc.lower()


def _patch_loopback_host_map(
    monkeypatch: pytest.MonkeyPatch,
    host_to_port: dict[str, int],
) -> None:
    """Route aiohttp connections for test LAN IPs strictly to loopback 127.0.0.1 fake ports."""
    original_resolve = TCPConnector._resolve_host

    async def _routed_resolve(
        self: TCPConnector, host: str, port: int, traces: list[Any] | None = None
    ) -> list[Any]:
        if host in host_to_port:
            return await original_resolve(self, "127.0.0.1", host_to_port[host], traces)
        return await original_resolve(self, host, port, traces)

    monkeypatch.setattr(TCPConnector, "_resolve_host", _routed_resolve)


async def test_lease_swap_suspends_displaced_pad_and_recovers_on_rediscovery(
    hass: HomeAssistant,
    socket_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lease swap pauses both pads, then resolves once both are seen."""
    # Complexity: linear scenario assertions across pre-swap, mid-swap, and post-rediscovery.
    pad_1 = FakeSomnusPad()
    pad_2 = FakeSomnusPad()
    ip_1, ip_2, port = "192.0.2.10", "192.0.2.20", 8080
    async with (
        TestServer(build_app(pad_1), host="127.0.0.1") as srv_1,
        TestServer(build_app(pad_2), host="127.0.0.1") as srv_2,
    ):
        _patch_loopback_host_map(monkeypatch, {ip_1: srv_1.port, ip_2: srv_2.port})
        mac_a, mac_b = "cc:ba:97:00:00:0a", "cc:ba:97:00:00:0b"
        entry_a = MockConfigEntry(
            domain=DOMAIN,
            title="Bedroom A",
            unique_id=mac_a,
            data={CONF_HOST: ip_1, CONF_PORT: port},
            options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
        )
        entry_b = MockConfigEntry(
            domain=DOMAIN,
            title="Bedroom B",
            unique_id=mac_b,
            data={CONF_HOST: ip_2, CONF_PORT: port},
            options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
        )
        entry_a.add_to_hass(hass)
        entry_b.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry_a.entry_id)
        await hass.async_block_till_done()
        assert entry_a.state is ConfigEntryState.LOADED
        assert entry_b.state is ConfigEntryState.LOADED

        entity_a = _climate_entity_id(hass, entry_a.entry_id)
        entity_b = _climate_entity_id(hass, entry_b.entry_id)

        # DHCP announces pad A at ip_2 (where B previously lived).
        pad_1.requests.clear()
        pad_2.requests.clear()
        swap_a = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_DHCP},
            data=DhcpServiceInfo(
                ip=ip_2,
                hostname="somnuslabsleeppad",
                macaddress=mac_a.replace(":", ""),
            ),
        )
        await hass.async_block_till_done()
        # Two known pads claimed ip_2: both are paused and each gets a fixable Repairs issue.
        assert (swap_a["type"], swap_a["reason"]) == (FlowResultType.ABORT, "already_configured")
        issue_reg = ir.async_get(hass)
        for paused in (entry_a, entry_b):
            assert paused.data.get(CONF_ADDRESS_SUSPENDED) is True
            assert paused.state is ConfigEntryState.SETUP_RETRY
            paused_issue = issue_reg.async_get_issue(
                DOMAIN, address_suspended_issue_id(paused.entry_id)
            )
            assert paused_issue is not None
            assert paused_issue.severity is ir.IssueSeverity.ERROR
            assert paused_issue.is_fixable is True
            assert paused_issue.translation_key == ISSUE_ADDRESS_SUSPENDED

        # Mid-swap: neither pad is polled or written to through either entry.
        pad_1.requests.clear()
        pad_2.requests.clear()
        for entity in (entity_a, entity_b):
            await hass.services.async_call(
                "climate", "turn_on", {"entity_id": entity}, blocking=True
            )
        assert pad_1.requests == []
        assert pad_2.requests == []

        # DHCP later reports pad B at ip_1: both stay paused (DHCP never resumes a paused entry).
        swap_b = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_DHCP},
            data=DhcpServiceInfo(
                ip=ip_1,
                hostname="somnuslabsleeppad",
                macaddress=mac_b.replace(":", ""),
            ),
        )
        await hass.async_block_till_done()
        assert (swap_b["type"], swap_b["reason"]) == (FlowResultType.ABORT, "already_configured")
        assert entry_a.state is ConfigEntryState.SETUP_RETRY
        assert entry_b.state is ConfigEntryState.SETUP_RETRY

        # Owner confirms the swapped addresses via Reconfigure (A -> ip_2, B -> ip_1).
        for entry, new_ip in ((entry_a, ip_2), (entry_b, ip_1)):
            flow = await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
            )
            res = await hass.config_entries.flow.async_configure(
                flow["flow_id"], {CONF_HOST: new_ip, CONF_PORT: port}
            )
            await hass.async_block_till_done()
            assert (res["type"], res["reason"]) == (FlowResultType.ABORT, "reconfigure_successful")

        assert entry_a.data[CONF_HOST] == ip_2
        assert entry_b.data[CONF_HOST] == ip_1
        for resumed in (entry_a, entry_b):
            assert CONF_ADDRESS_SUSPENDED not in resumed.data
            assert resumed.state is ConfigEntryState.LOADED
            assert (
                issue_reg.async_get_issue(DOMAIN, address_suspended_issue_id(resumed.entry_id))
                is None
            )
        assert _climate_entity_id(hass, entry_b.entry_id) == entity_b

        # Post-swap: B writes only to pad_1, A writes only to pad_2.
        pad_1.requests.clear()
        pad_2.requests.clear()
        await hass.services.async_call("climate", "turn_on", {"entity_id": entity_b}, blocking=True)
        await hass.services.async_call(
            "climate", "turn_off", {"entity_id": entity_a}, blocking=True
        )
        assert [r.path for r in pad_1.requests if r.method == "POST"] == ["/api/power"]
        assert [r.path for r in pad_2.requests if r.method == "POST"] == ["/api/power"]
        assert pad_1.sides["side0"].is_on is True
        assert pad_2.sides["side0"].is_on is False


async def test_suspended_entry_reconfigure_unload_reload_and_cold_setup(
    hass: HomeAssistant,
    socket_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconfigure clears suspension; unload removes issue; reload/cold setup never probe."""
    # Complexity: linear lifecycle scenario assertions; cognitive complexity stays low.
    pad_a = FakeSomnusPad()
    pad_b = FakeSomnusPad()
    ip_a, ip_b, ip_c, port = "192.0.2.30", "192.0.2.40", "192.0.2.50", 8080
    async with (
        TestServer(build_app(pad_a), host="127.0.0.1") as srv_a,
        TestServer(build_app(pad_b), host="127.0.0.1") as srv_b,
    ):
        _patch_loopback_host_map(
            monkeypatch, {ip_a: srv_a.port, ip_b: srv_b.port, ip_c: srv_b.port}
        )
        entry_b = MockConfigEntry(
            domain=DOMAIN,
            title="Guest Bed",
            unique_id="cc:ba:97:00:01:0b",
            data={CONF_HOST: ip_a, CONF_PORT: port},
            options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
        )
        entry_a = MockConfigEntry(
            domain=DOMAIN,
            title="Main Bed",
            unique_id="cc:ba:97:00:01:0a",
            data={CONF_HOST: ip_b, CONF_PORT: port},
            options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
        )
        entry_b.add_to_hass(hass)
        entry_a.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry_b.entry_id)
        await hass.async_block_till_done()
        assert entry_a.state is ConfigEntryState.LOADED
        assert entry_b.state is ConfigEntryState.LOADED

        # A is seen at ip_a, where B is bound: both entries pause with their own Repairs issues.
        await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_DHCP},
            data=DhcpServiceInfo(
                ip=ip_a,
                hostname="somnuslabsleeppad",
                macaddress="ccba9700010a",
            ),
        )
        await hass.async_block_till_done()
        issue_reg = ir.async_get(hass)
        issue_b = address_suspended_issue_id(entry_b.entry_id)
        issue_a = address_suspended_issue_id(entry_a.entry_id)
        assert entry_a.state is ConfigEntryState.SETUP_RETRY
        assert entry_b.state is ConfigEntryState.SETUP_RETRY
        assert issue_reg.async_get_issue(DOMAIN, issue_b) is not None
        assert issue_reg.async_get_issue(DOMAIN, issue_a) is not None

        # HA's setup retry while in SETUP_RETRY replaces the watcher and makes no requests.
        pad_a.requests.clear()
        async with entry_b.setup_lock:
            await entry_b.async_setup(hass)
        assert entry_b.state is ConfigEntryState.SETUP_RETRY
        assert pad_a.requests == []
        assert issue_reg.async_get_issue(DOMAIN, issue_b) is not None

        # Reloading a still-suspended entry preserves its issue and makes zero requests.
        assert not await hass.config_entries.async_reload(entry_b.entry_id)
        assert pad_a.requests == []
        assert issue_reg.async_get_issue(DOMAIN, issue_b) is not None

        # Unloading a paused entry clears its Repairs issue; re-setup recreates it with zero IO.
        assert await hass.config_entries.async_unload(entry_b.entry_id)
        assert entry_b.state is ConfigEntryState.NOT_LOADED
        assert issue_reg.async_get_issue(DOMAIN, issue_b) is None

        assert not await hass.config_entries.async_setup(entry_b.entry_id)
        assert pad_a.requests == []
        assert issue_reg.async_get_issue(DOMAIN, issue_b) is not None

        # Reconfiguring B to a free address resumes B only; A stays paused until the owner acts.
        reconf = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_RECONFIGURE, "entry_id": entry_b.entry_id},
        )
        ok_res = await hass.config_entries.flow.async_configure(
            reconf["flow_id"], {CONF_HOST: ip_c, CONF_PORT: port}
        )
        await hass.async_block_till_done()
        assert (ok_res["type"], ok_res["reason"]) == (
            FlowResultType.ABORT,
            "reconfigure_successful",
        )
        assert entry_b.data == {CONF_HOST: ip_c, CONF_PORT: port}
        assert entry_b.state is ConfigEntryState.LOADED
        assert issue_reg.async_get_issue(DOMAIN, issue_b) is None
        assert entry_a.state is ConfigEntryState.SETUP_RETRY
        assert issue_reg.async_get_issue(DOMAIN, issue_a) is not None

        # Reconfiguring A to B's active address ip_c is rejected.
        reconf_dup = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_RECONFIGURE, "entry_id": entry_a.entry_id},
        )
        dup_res = await hass.config_entries.flow.async_configure(
            reconf_dup["flow_id"], {CONF_HOST: ip_c, CONF_PORT: port}
        )
        assert (dup_res["type"], dup_res["reason"]) == (
            FlowResultType.ABORT,
            "already_configured",
        )

        # Owner reconfigures A to ip_a to resume it.
        reconf_a = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_RECONFIGURE, "entry_id": entry_a.entry_id},
        )
        ok_a = await hass.config_entries.flow.async_configure(
            reconf_a["flow_id"], {CONF_HOST: ip_a, CONF_PORT: port}
        )
        await hass.async_block_till_done()
        assert (ok_a["type"], ok_a["reason"]) == (FlowResultType.ABORT, "reconfigure_successful")
        assert entry_a.data == {CONF_HOST: ip_a, CONF_PORT: port}
        assert entry_a.state is ConfigEntryState.LOADED
        assert issue_reg.async_get_issue(DOMAIN, issue_a) is None

        # Cold-boot setup of an entry flagged suspended without cached metadata also refuses IO.
        cold = MockConfigEntry(
            domain=DOMAIN,
            title="Cold Suspended",
            unique_id="cc:ba:97:00:01:0c",
            data={CONF_HOST: ip_a, CONF_PORT: port, CONF_ADDRESS_SUSPENDED: True},
            options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
        )
        cold.add_to_hass(hass)
        pad_a.requests.clear()
        assert not await hass.config_entries.async_setup(cold.entry_id)
        assert cold.state is ConfigEntryState.SETUP_RETRY
        assert pad_a.requests == []


@pytest.mark.parametrize("bad_host", ["xn--x", ["pad.local"]], ids=["idna", "list"])
async def test_invalid_idna_and_list_stored_host_skipped_for_unrelated_setup(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    bad_host: object,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Stored invalid IDNA or list host logs once and never blocks unrelated setup."""
    broken = MockConfigEntry(
        domain=DOMAIN,
        title="Malformed Entry",
        data={CONF_HOST: bad_host, CONF_PORT: 8080},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    broken.add_to_hass(hass)

    with caplog.at_level("WARNING", logger="custom_components.somnus"):
        form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            form["flow_id"],
            {
                CONF_HOST: fake_pad.host,
                CONF_PORT: fake_pad.port,
                CONF_ZONE_MODE: ZoneMode.SINGLE.value,
            },
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    warnings = [
        record
        for record in caplog.records
        if "invalid IP endpoint" in record.getMessage() and broken.entry_id in record.getMessage()
    ]
    assert len(warnings) == 1


async def test_invalid_idna_typed_in_user_and_reconfigure_forms(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
) -> None:
    """Typing xn--x in user or reconfigure returns invalid_ip instead of raising."""
    user_form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    user_res = await hass.config_entries.flow.async_configure(
        user_form["flow_id"],
        {
            CONF_HOST: "xn--x",
            CONF_PORT: fake_pad.port,
            CONF_ZONE_MODE: ZoneMode.SINGLE.value,
        },
    )
    assert user_res["type"] is FlowResultType.FORM
    assert user_res["errors"] == {CONF_HOST: "invalid_ip"}

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Existing",
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    entry.add_to_hass(hass)
    reconf_form = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    reconf_res = await hass.config_entries.flow.async_configure(
        reconf_form["flow_id"], {CONF_HOST: "xn--x", CONF_PORT: fake_pad.port}
    )
    assert reconf_res["type"] is FlowResultType.FORM
    assert reconf_res["errors"] == {CONF_HOST: "invalid_ip"}


async def _dhcp_announce(hass: HomeAssistant, host: str, mac: str) -> dict[str, Any]:
    """Send a DHCP discovery announcement for host and mac."""
    return dict(
        await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_DHCP},
            data=DhcpServiceInfo(
                ip=host,
                hostname="somnuslabsleeppad",
                macaddress=mac.replace(":", ""),
            ),
        )
    )


def _assert_exception_translation(exception_key: str) -> None:
    """Verify an exception translation key exists across strings.json and en/de/sv."""
    comp_dir = Path(__file__).resolve().parents[2] / "custom_components" / "somnus"
    for rel in (
        "strings.json",
        "translations/en.json",
        "translations/de.json",
        "translations/sv.json",
    ):
        payload = json.loads((comp_dir / rel).read_text(encoding="utf-8"))
        assert payload["exceptions"][exception_key]["message"].strip()


async def test_unseen_dhcp_mac_suspends_registered_owner_and_blocks_climate_writes(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unseen MAC at a registered pad's address suspends the owner with zero POSTs."""
    monkeypatch.setattr(config_flow, "DEFAULT_PORT", fake_pad.port)
    displaced = MockConfigEntry(
        domain=DOMAIN,
        title="Bedroom B",
        unique_id="cc:ba:97:00:00:0b",
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    displaced.add_to_hass(hass)
    assert await hass.config_entries.async_setup(displaced.entry_id)
    await hass.async_block_till_done()
    entity_b = _climate_entity_id(hass, displaced.entry_id)

    discovery = await _dhcp_announce(hass, fake_pad.host, "cc:ba:97:00:00:0a")
    await hass.async_block_till_done()

    assert (discovery["type"], discovery["reason"]) == (
        FlowResultType.ABORT,
        "already_configured",
    )
    assert displaced.data.get(CONF_ADDRESS_SUSPENDED) is True
    assert displaced.state is ConfigEntryState.SETUP_RETRY
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, address_suspended_issue_id(displaced.entry_id)
    )
    assert issue is not None
    assert issue.is_fixable is True
    assert issue.translation_key == ISSUE_ADDRESS_SUSPENDED
    assert issue.translation_placeholders == {"entry": "Bedroom B"}

    fake_pad.pad.requests.clear()
    await hass.services.async_call("climate", "turn_on", {"entity_id": entity_b}, blocking=True)
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": entity_b, "temperature": 21.0},
        blocking=True,
    )
    assert [r.path for r in fake_pad.pad.requests if r.method == "POST"] == []

    # Owner removes the old entry, then the replacement pad can be discovered and added.
    await hass.config_entries.async_remove(displaced.entry_id)
    await hass.async_block_till_done()
    card = await _dhcp_announce(hass, fake_pad.host, "cc:ba:97:00:00:0a")
    assert card["step_id"] == "discovery_confirm"
    confirmed = await hass.config_entries.flow.async_configure(
        card["flow_id"],
        {CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    await hass.async_block_till_done()
    assert confirmed["type"] is FlowResultType.CREATE_ENTRY
    new_entry = confirmed["result"]
    assert new_entry.unique_id == "cc:ba:97:00:00:0a"
    assert new_entry.state is ConfigEntryState.LOADED
    assert hass.config_entries.async_entries(DOMAIN) == [new_entry]


async def test_write_while_displaced_reload_waits_raises_and_sends_zero_posts(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
) -> None:
    """Writes issued while displacement reload waits on setup_lock never send POSTs."""
    displaced = MockConfigEntry(
        domain=DOMAIN,
        title="Bedroom B",
        unique_id="cc:ba:97:00:00:0b",
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    displaced.add_to_hass(hass)
    assert await hass.config_entries.async_setup(displaced.entry_id)
    await hass.async_block_till_done()
    entity_b = _climate_entity_id(hass, displaced.entry_id)

    rival = MockConfigEntry(
        domain=DOMAIN,
        title="Bedroom A",
        unique_id="cc:ba:97:00:00:0a",
        data={CONF_HOST: "192.0.2.99", CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    rival.add_to_hass(hass)

    async with displaced.setup_lock:
        await _dhcp_announce(hass, fake_pad.host, "cc:ba:97:00:00:0a")
        assert displaced.data.get(CONF_ADDRESS_SUSPENDED) is True
        fake_pad.pad.requests.clear()
        with pytest.raises(HomeAssistantError) as err_power:
            await hass.services.async_call(
                "climate", "turn_on", {"entity_id": entity_b}, blocking=True
            )
        assert err_power.value.translation_key == "endpoint_changed"
        with pytest.raises(HomeAssistantError) as err_temp:
            await hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": entity_b, "temperature": 22.0},
                blocking=True,
            )
        assert err_temp.value.translation_key == "endpoint_changed"
        assert [r.path for r in fake_pad.pad.requests if r.method == "POST"] == []

    await hass.async_block_till_done()
    assert displaced.state is ConfigEntryState.SETUP_RETRY
    # The rival's pad was seen at the contested address; it is paused there, not moved onto it.
    assert rival.data[CONF_HOST] == "192.0.2.99"
    assert rival.data.get(CONF_ADDRESS_SUSPENDED) is True
    _assert_exception_translation("endpoint_changed")


async def test_write_queued_on_client_lock_aborts_after_synchronous_suspension(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write waiting on the client write lock rechecks the guard before sending."""
    monkeypatch.setattr(config_flow, "DEFAULT_PORT", fake_pad.port)
    displaced = MockConfigEntry(
        domain=DOMAIN,
        title="Bedroom B",
        unique_id="cc:ba:97:00:00:0b",
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    displaced.add_to_hass(hass)
    assert await hass.config_entries.async_setup(displaced.entry_id)
    await hass.async_block_till_done()
    entity_b = _climate_entity_id(hass, displaced.entry_id)
    coordinator = displaced.runtime_data

    fake_pad.pad.requests.clear()
    async with displaced.setup_lock:
        await coordinator.client._lock.acquire()
        try:
            write_task = asyncio.create_task(
                hass.services.async_call(
                    "climate", "turn_on", {"entity_id": entity_b}, blocking=True
                )
            )
            await asyncio.sleep(0)
            await _dhcp_announce(hass, fake_pad.host, "cc:ba:97:00:00:0a")
        finally:
            coordinator.client._lock.release()
        with pytest.raises(HomeAssistantError) as err:
            await write_task
        assert err.value.translation_key == "endpoint_changed"
    await hass.async_block_till_done()
    assert [r.path for r in fake_pad.pad.requests if r.method == "POST"] == []


async def test_known_mac_move_invalidates_old_coordinator_until_reload_finishes(
    hass: HomeAssistant,
    socket_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Moving a known MAC invalidates its old coordinator before reload completes."""
    pad_old = FakeSomnusPad()
    pad_new = FakeSomnusPad()
    ip_old, ip_new, port = "192.0.2.51", "192.0.2.52", 8080
    async with (
        TestServer(build_app(pad_old), host="127.0.0.1") as srv_old,
        TestServer(build_app(pad_new), host="127.0.0.1") as srv_new,
    ):
        _patch_loopback_host_map(monkeypatch, {ip_old: srv_old.port, ip_new: srv_new.port})
        entry_a = MockConfigEntry(
            domain=DOMAIN,
            title="Pad A",
            unique_id="cc:ba:97:00:00:0a",
            data={CONF_HOST: ip_old, CONF_PORT: port},
            options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
        )
        entry_a.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry_a.entry_id)
        await hass.async_block_till_done()
        entity_a = _climate_entity_id(hass, entry_a.entry_id)

        async with entry_a.setup_lock:
            await _dhcp_announce(hass, ip_new, "cc:ba:97:00:00:0a")
            pad_old.requests.clear()
            pad_new.requests.clear()
            with pytest.raises(HomeAssistantError) as err:
                await hass.services.async_call(
                    "climate", "turn_on", {"entity_id": entity_a}, blocking=True
                )
            assert err.value.translation_key == "endpoint_changed"
            assert [r.path for r in pad_old.requests if r.method == "POST"] == []
            assert [r.path for r in pad_new.requests if r.method == "POST"] == []

        await hass.async_block_till_done()
        assert entry_a.state is ConfigEntryState.LOADED
        assert entry_a.data[CONF_HOST] == ip_new
        await hass.services.async_call("climate", "turn_on", {"entity_id": entity_a}, blocking=True)
        assert [r.path for r in pad_old.requests if r.method == "POST"] == []
        assert [r.path for r in pad_new.requests if r.method == "POST"] == ["/api/power"]


async def test_concurrent_manual_ip_spellings_load_single_controller(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two concurrent manual flows with equivalent IP spellings load only one controller."""
    spellings = (fake_pad.host, f"::ffff:{fake_pad.host}")

    both_probed = asyncio.Event()
    probed = 0
    real_validate = config_flow._async_validate_pad

    async def _barrier_validate(h: HomeAssistant, host: str, port: int) -> str | None:
        nonlocal probed
        result = await real_validate(h, host, port)
        probed += 1
        if probed == 2:
            both_probed.set()
        await asyncio.wait_for(both_probed.wait(), 5)
        return result

    monkeypatch.setattr(config_flow, "_async_validate_pad", _barrier_validate)

    async def _manual(addr: str) -> dict[str, Any]:
        form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        return dict(
            await hass.config_entries.flow.async_configure(
                form["flow_id"],
                {CONF_HOST: addr, CONF_PORT: fake_pad.port, CONF_ZONE_MODE: ZoneMode.SINGLE.value},
            )
        )

    results = await asyncio.gather(*(_manual(addr) for addr in spellings))
    await hass.async_block_till_done()

    assert sorted(r["type"].value for r in results) == ["abort", "create_entry"]
    aborted = next(r for r in results if r["type"] is FlowResultType.ABORT)
    assert aborted["reason"] == "already_configured"
    loaded = [
        e for e in hass.config_entries.async_entries(DOMAIN) if e.state is ConfigEntryState.LOADED
    ]
    assert len(loaded) == 1


async def test_endpoint_reservation_blocks_dhcp_confirm_and_expires_after_ttl(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Active reservations block DHCP confirm and auto-expire after 60 seconds."""
    # Pre-reserve an unrelated endpoint and confirm 60s expiry clears it cleanly.
    orphan_key = ("192.0.2.77", 8080)
    async_reserve_endpoint(hass, orphan_key)
    assert async_has_reserved_endpoint(hass, orphan_key) is True
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert async_has_reserved_endpoint(hass, orphan_key) is False

    # Active reservation blocks DHCP confirm before probing (with port) and after probing.
    disc = await _dhcp_announce(hass, fake_pad.host, "cc:ba:97:00:00:aa")
    assert disc["type"] is FlowResultType.FORM
    key = (fake_pad.host, fake_pad.port)
    async_reserve_endpoint(hass, key)
    res = await hass.config_entries.flow.async_configure(
        disc["flow_id"],
        {CONF_PORT: fake_pad.port, CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    assert (res["type"], res["reason"]) == (FlowResultType.ABORT, "already_configured")

    # Reservation added during default-port probe also blocks post-probe DHCP confirm.
    monkeypatch.setattr(config_flow, "DEFAULT_PORT", fake_pad.port)
    disc2 = await _dhcp_announce(hass, fake_pad.host, "cc:ba:97:00:00:ab")
    assert (disc2["type"], disc2["reason"]) == (FlowResultType.ABORT, "already_configured")
    # Leave the reservation active through teardown to exercise shutdown timer cleanup.


async def test_dhcp_with_two_manual_entries_on_same_endpoint_does_not_guess_mac(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When multiple manual entries already share host:port, DHCP does not assign MAC."""
    monkeypatch.setattr(config_flow, "DEFAULT_PORT", fake_pad.port)
    first = MockConfigEntry(
        domain=DOMAIN,
        title="Manual 1",
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    second = MockConfigEntry(
        domain=DOMAIN,
        title="Manual 2",
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    first.add_to_hass(hass)
    second.add_to_hass(hass)

    res = await _dhcp_announce(hass, fake_pad.host, "cc:ba:97:00:00:cc")
    assert (res["type"], res["reason"]) == (FlowResultType.ABORT, "already_configured")
    assert first.unique_id is None
    assert second.unique_id is None


async def test_legacy_duplicate_endpoint_issue_deleted_on_setup_and_removal(
    hass: HomeAssistant,
    fake_pad: RunningFakePad,
) -> None:
    """Leftover duplicate_endpoint_<entry_id> issues are deleted on setup and removal."""
    issue_reg = ir.async_get(hass)
    entry_setup = MockConfigEntry(
        domain=DOMAIN,
        title="Upgraded Setup Pad",
        data={CONF_HOST: fake_pad.host, CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    entry_setup.add_to_hass(hass)
    setup_issue_id = f"{LEGACY_ISSUE_DUPLICATE_ENDPOINT}_{entry_setup.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        setup_issue_id,
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=LEGACY_ISSUE_DUPLICATE_ENDPOINT,
    )
    assert issue_reg.async_get_issue(DOMAIN, setup_issue_id) is not None

    assert await hass.config_entries.async_setup(entry_setup.entry_id)
    await hass.async_block_till_done()
    assert issue_reg.async_get_issue(DOMAIN, setup_issue_id) is None

    entry_remove = MockConfigEntry(
        domain=DOMAIN,
        title="Upgraded Removed Pad",
        data={CONF_HOST: "192.0.2.88", CONF_PORT: fake_pad.port},
        options={CONF_ZONE_MODE: ZoneMode.SINGLE.value},
    )
    entry_remove.add_to_hass(hass)
    remove_issue_id = f"{LEGACY_ISSUE_DUPLICATE_ENDPOINT}_{entry_remove.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        remove_issue_id,
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=LEGACY_ISSUE_DUPLICATE_ENDPOINT,
    )
    assert issue_reg.async_get_issue(DOMAIN, remove_issue_id) is not None

    await hass.config_entries.async_remove(entry_remove.entry_id)
    await hass.async_block_till_done()
    assert issue_reg.async_get_issue(DOMAIN, remove_issue_id) is None
