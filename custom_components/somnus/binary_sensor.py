"""Binary sensor platform for the Somnus Lab integration."""

from __future__ import annotations

from typing import override

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.binary_sensor.const import BinarySensorDeviceClass
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SomnusConfigEntry, SomnusDataUpdateCoordinator
from .entity import SomnusEntity
from .somnus_local import Side, ZoneMode

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SomnusConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Somnus diagnostic binary sensors from a config entry."""
    coordinator = entry.runtime_data
    single_mode = coordinator.zone_mode is ZoneMode.SINGLE
    sides = (Side.ZONE_1,) if single_mode else (Side.ZONE_1, Side.ZONE_2)
    entities: list[BinarySensorEntity] = [
        SomnusWaterLowBinarySensorEntity(coordinator, side, single_mode=single_mode)
        for side in sides
    ]
    entities.append(SomnusFaultBinarySensorEntity(coordinator))
    async_add_entities(entities)


class SomnusWaterLowBinarySensorEntity(SomnusEntity, BinarySensorEntity):
    """Diagnostic binary sensor reporting low water level."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: SomnusDataUpdateCoordinator,
        side: Side,
        *,
        single_mode: bool,
    ) -> None:
        """Initialize the water-low binary sensor."""
        super().__init__(coordinator)
        self._side = side
        self._single_mode = single_mode
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{side.value}_water_low"
        if single_mode:
            self._attr_translation_key = "water_low"
        else:
            self._attr_translation_key = (
                "zone_1_water_low" if side is Side.ZONE_1 else "zone_2_water_low"
            )

    @property
    @override
    def is_on(self) -> bool:
        """Return True if low water is reported (either side in single mode)."""
        if self._single_mode:
            return (
                self.coordinator.data.zone(Side.ZONE_1).water_low
                or self.coordinator.data.zone(Side.ZONE_2).water_low
            )
        return self.coordinator.data.zone(self._side).water_low


class SomnusFaultBinarySensorEntity(SomnusEntity, BinarySensorEntity):
    """Diagnostic binary sensor reporting a pad-level fault."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "fault"

    def __init__(self, coordinator: SomnusDataUpdateCoordinator) -> None:
        """Initialize the device fault binary sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_fault"

    @property
    @override
    def is_on(self) -> bool:
        """Return True when the pad reports an error."""
        return self.coordinator.data.error
