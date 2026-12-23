"""Base entity for the Somnus Lab integration."""

from __future__ import annotations

from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DEFAULT_NAME, DOMAIN, MANUFACTURER, MODEL
from .coordinator import SomnusDataUpdateCoordinator


class SomnusEntity(CoordinatorEntity[SomnusDataUpdateCoordinator]):
    """Base entity attached to a Somnus Sleep Pad device."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: SomnusDataUpdateCoordinator) -> None:
        """Initialize the base entity with stable entry-based device identity."""
        super().__init__(coordinator)
        entry = coordinator.config_entry
        mac = entry.unique_id
        self._attr_device_info = DeviceInfo(
            connections={(CONNECTION_NETWORK_MAC, mac)} if mac is not None else set(),
            identifiers={(DOMAIN, entry.entry_id)},
            manufacturer=MANUFACTURER,
            model=MODEL,
            name=DEFAULT_NAME,
        )
