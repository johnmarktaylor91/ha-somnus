"""Base entity for the Somnus Lab integration."""

from __future__ import annotations

from homeassistant.const import ATTR_CONNECTIONS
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
        device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            manufacturer=MANUFACTURER,
            model=MODEL,
            name=DEFAULT_NAME,
        )
        if entry.unique_id is not None:
            device_info[ATTR_CONNECTIONS] = {(CONNECTION_NETWORK_MAC, entry.unique_id)}
        self._attr_device_info = device_info
