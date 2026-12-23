"""The Somnus Lab integration."""

from __future__ import annotations

import asyncio
from types import MappingProxyType
from typing import Final

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later

from .const import (
    CONF_ADDRESS_SUSPENDED,
    CONF_LAST_SEEN_HOST,
    DEFAULT_PORT,
    DOMAIN,
    ISSUE_ADDRESS_SUSPENDED,
    ISSUE_MULTIPLE_PADS,
    LEGACY_ISSUE_AMBIGUOUS_HOSTNAME,
    LEGACY_ISSUE_DUPLICATE_ENDPOINT,
    address_suspended_issue_id,
    parse_ip_endpoint,
)
from .coordinator import (
    SomnusConfigEntry,
    SomnusDataUpdateCoordinator,
    bump_endpoint_generation,
    clear_endpoint_generation,
)
from .observations import clear_entry_observed_macs, sync_entry_observed_macs, with_observed_macs
from .somnus_local import Side, ZoneMode

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.SENSOR,
]

_DHCP_DOMAIN: Final = "dhcp"
_RELOADABLE: Final = (
    ConfigEntryState.LOADED,
    ConfigEntryState.SETUP_IN_PROGRESS,
    ConfigEntryState.SETUP_RETRY,
)
_SUSPENDED_UNLOAD_WATCHERS_KEY: Final = f"{DOMAIN}_suspended_unload_watchers"
_ENDPOINT_LOCK_KEY: Final = f"{DOMAIN}_endpoint_lock"
_ENDPOINT_RESERVATIONS_KEY: Final = f"{DOMAIN}_endpoint_reservations"
_ENDPOINT_RESERVATIONS_STOP_KEY: Final = f"{DOMAIN}_endpoint_reservations_stop"
_ENDPOINT_RESERVATION_TTL: Final[float] = 60.0

type _ReservationMap = dict[tuple[str, int], CALLBACK_TYPE]


@callback
def get_endpoint_lock(hass: HomeAssistant) -> asyncio.Lock:
    """Return the shared lock serializing endpoint checks and reservations."""
    lock: asyncio.Lock | None = hass.data.get(_ENDPOINT_LOCK_KEY)
    if lock is None:
        lock = asyncio.Lock()
        hass.data[_ENDPOINT_LOCK_KEY] = lock
    return lock


@callback
def _async_ensure_reservation_stop_cleanup(hass: HomeAssistant) -> None:
    """Register one-shot shutdown cleanup so pending reservation timers never leak."""
    if _ENDPOINT_RESERVATIONS_STOP_KEY in hass.data:
        return

    @callback
    def _clear_on_stop(_event: Event) -> None:
        hass.data.pop(_ENDPOINT_RESERVATIONS_STOP_KEY, None)
        reservations: _ReservationMap | None = hass.data.pop(_ENDPOINT_RESERVATIONS_KEY, None)
        if reservations is not None:
            for cancel in reservations.values():
                cancel()

    hass.data[_ENDPOINT_RESERVATIONS_STOP_KEY] = hass.bus.async_listen_once(
        EVENT_HOMEASSISTANT_STOP, _clear_on_stop
    )


@callback
def async_has_reserved_endpoint(
    hass: HomeAssistant,
    target_key: tuple[str, int],
) -> bool:
    """Return True if target_key has an active endpoint reservation."""
    reservations: _ReservationMap | None = hass.data.get(_ENDPOINT_RESERVATIONS_KEY)
    return bool(reservations and target_key in reservations)


@callback
def async_reserve_endpoint(
    hass: HomeAssistant,
    target_key: tuple[str, int],
) -> None:
    """Reserve target_key until async_setup_entry clears it or the TTL expires."""
    reservations: _ReservationMap = hass.data.setdefault(_ENDPOINT_RESERVATIONS_KEY, {})
    _async_ensure_reservation_stop_cleanup(hass)

    @callback
    def _expire(_now: object) -> None:
        reservations.pop(target_key, None)

    reservations[target_key] = async_call_later(hass, _ENDPOINT_RESERVATION_TTL, _expire)


def _stored_endpoint_key(entry: ConfigEntry) -> tuple[str, int] | None:
    """Return canonical (ip, port) from entry.data when valid, else None."""
    try:
        return parse_ip_endpoint(entry.data.get(CONF_HOST), entry.data.get(CONF_PORT, DEFAULT_PORT))
    except ValueError:
        return None


@callback
def async_release_endpoint_reservation(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove any pending reservation matching an entry's stored endpoint."""
    reservations: _ReservationMap | None = hass.data.get(_ENDPOINT_RESERVATIONS_KEY)
    if not reservations:
        return
    if (stored_key := _stored_endpoint_key(entry)) is not None and (
        cancel := reservations.pop(stored_key, None)
    ) is not None:
        cancel()


@callback
def drop_dhcp_key(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove any DHCP discovery key so deleting an entry never replays an address."""
    if _DHCP_DOMAIN in entry.discovery_keys:
        kept = {name: keys for name, keys in entry.discovery_keys.items() if name != _DHCP_DOMAIN}
        hass.config_entries.async_update_entry(entry, discovery_keys=MappingProxyType(kept))


@callback
def async_update_multiple_pads_issue(
    hass: HomeAssistant, *, removed_entry_id: str | None = None
) -> None:
    """Show the fixed-address advice while two or more Somnus config entries exist.

    The pad's Local API reports no serial number or MAC address, so the integration cannot
    verify which pad answers at an address; the only protection is a fixed address per pad.
    """
    pads = [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN, include_ignore=False)
        if entry.entry_id != removed_entry_id
    ]
    if len(pads) < 2:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_MULTIPLE_PADS)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_MULTIPLE_PADS,
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_MULTIPLE_PADS,
    )


@callback
def async_clear_legacy_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Delete leftover issues from earlier builds for entry_id."""
    for prefix in (LEGACY_ISSUE_DUPLICATE_ENDPOINT, LEGACY_ISSUE_AMBIGUOUS_HOSTNAME):
        ir.async_delete_issue(hass, DOMAIN, f"{prefix}_{entry_id}")


@callback
def async_create_address_suspended_issue(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Create or refresh the fixable Repairs issue for a paused config entry."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        address_suspended_issue_id(entry.entry_id),
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_ADDRESS_SUSPENDED,
        translation_placeholders={"entry": entry.title},
        data={"entry_id": entry.entry_id},
    )


@callback
def async_clear_address_suspended_issue(
    hass: HomeAssistant,
    entry_id: str,
    *,
    unwatch: bool = True,
) -> None:
    """Delete the paused-address Repairs issue for entry_id."""
    ir.async_delete_issue(hass, DOMAIN, address_suspended_issue_id(entry_id))
    if unwatch:
        watchers: dict[str, CALLBACK_TYPE] | None = hass.data.get(_SUSPENDED_UNLOAD_WATCHERS_KEY)
        if watchers is not None and (unsub := watchers.pop(entry_id, None)) is not None:
            unsub()


@callback
def clear_last_seen_host(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove any stale DHCP last-seen host suggestion from entry."""
    if CONF_LAST_SEEN_HOST in entry.data:
        updated_data = {k: v for k, v in entry.data.items() if k != CONF_LAST_SEEN_HOST}
        hass.config_entries.async_update_entry(entry, data=updated_data)


@callback
def pause_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    last_seen_host: str | None = None,
) -> bool:
    """Pause polls and writes for entry, cancel outstanding writes, and raise its Repairs issue."""
    was_paused = bool(entry.data.get(CONF_ADDRESS_SUSPENDED))
    bump_endpoint_generation(hass, entry.entry_id)
    updated_data = {**entry.data, CONF_ADDRESS_SUSPENDED: True}
    if last_seen_host is not None:
        if last_seen_host == entry.data.get(CONF_HOST):
            updated_data.pop(CONF_LAST_SEEN_HOST, None)
        else:
            updated_data[CONF_LAST_SEEN_HOST] = last_seen_host
    hass.config_entries.async_update_entry(entry, data=updated_data)
    drop_dhcp_key(hass, entry)
    async_create_address_suspended_issue(hass, entry)
    if not was_paused and entry.state in _RELOADABLE:
        hass.config_entries.async_schedule_reload(entry.entry_id)
    return not was_paused


@callback
def unbind_paused_host(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Release a paused entry's stale host when the owner binds another paused entry there."""
    bump_endpoint_generation(hass, entry.entry_id)
    updated_data = with_observed_macs({k: v for k, v in entry.data.items() if k != CONF_HOST}, None)
    hass.config_entries.async_update_entry(entry, data=updated_data)
    sync_entry_observed_macs(hass, entry)
    async_create_address_suspended_issue(hass, entry)


@callback
def _async_watch_suspended_unload(hass: HomeAssistant, entry: SomnusConfigEntry) -> None:
    """Clear a paused entry's Repairs issue when the entry is unloaded to NOT_LOADED."""
    watchers: dict[str, CALLBACK_TYPE] = hass.data.setdefault(_SUSPENDED_UNLOAD_WATCHERS_KEY, {})
    if (previous := watchers.pop(entry.entry_id, None)) is not None:
        previous()

    @callback
    def _on_state_change() -> None:
        if entry.state is ConfigEntryState.NOT_LOADED:
            watchers.pop(entry.entry_id, None)
            unsub()
            async_clear_address_suspended_issue(hass, entry.entry_id, unwatch=False)

    unsub = entry.async_on_state_change(_on_state_change)
    watchers[entry.entry_id] = unsub


def _async_remove_zone_2_entities(hass: HomeAssistant, entry: SomnusConfigEntry) -> None:
    """Remove zone-2 entities from the entity registry when in single-zone mode."""
    entity_registry = er.async_get(hass)
    zone_2_unique_ids = {
        f"{entry.entry_id}_{Side.ZONE_2.value}_climate",
        f"{entry.entry_id}_{Side.ZONE_2.value}_temperature",
        f"{entry.entry_id}_{Side.ZONE_2.value}_target_temperature",
        f"{entry.entry_id}_{Side.ZONE_2.value}_water_low",
    }
    for entity_entry in er.async_entries_for_config_entry(entity_registry, entry.entry_id):
        if entity_entry.unique_id in zone_2_unique_ids:
            entity_registry.async_remove(entity_entry.entity_id)


async def async_setup_entry(hass: HomeAssistant, entry: SomnusConfigEntry) -> bool:
    """Set up Somnus Lab from a config entry."""
    sync_entry_observed_macs(hass, entry)
    drop_dhcp_key(hass, entry)
    async_release_endpoint_reservation(hass, entry)
    async_clear_legacy_issues(hass, entry.entry_id)
    async_update_multiple_pads_issue(hass)
    if entry.data.get(CONF_ADDRESS_SUSPENDED):
        async_create_address_suspended_issue(hass, entry)
        _async_watch_suspended_unload(hass, entry)
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key=ISSUE_ADDRESS_SUSPENDED,
        )
    if _stored_endpoint_key(entry) is None:
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="invalid_ip_address",
        )

    coordinator = SomnusDataUpdateCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    if coordinator.zone_mode is ZoneMode.SINGLE:
        _async_remove_zone_2_entities(hass, entry)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SomnusConfigEntry) -> bool:
    """Unload a Somnus Lab config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        entry.runtime_data.async_clear_issues()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: SomnusConfigEntry) -> None:
    """Remove Repairs issues and metadata tied to a deleted config entry."""
    async_clear_address_suspended_issue(hass, entry.entry_id)
    async_clear_legacy_issues(hass, entry.entry_id)
    async_release_endpoint_reservation(hass, entry)
    clear_entry_observed_macs(hass, entry.entry_id)
    clear_endpoint_generation(hass, entry.entry_id)
    async_update_multiple_pads_issue(hass, removed_entry_id=entry.entry_id)
