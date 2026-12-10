"""Diagnostics support for the Somnus Lab integration."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant

from .const import CONF_LAST_SEEN_HOST, CONF_OBSERVED_MACS
from .coordinator import SomnusConfigEntry
from .somnus_local import __version__ as LIBRARY_VERSION

TO_REDACT: set[str] = {
    CONF_HOST,
    CONF_LAST_SEEN_HOST,
    CONF_OBSERVED_MACS,
    "unique_id",
    "mac",
    "macaddress",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: SomnusConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a Somnus Lab config entry."""
    coordinator = entry.runtime_data
    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
            "unique_id": REDACTED if entry.unique_id is not None else None,
        },
        "zone_mode": coordinator.zone_mode.value,
        "last_update_success": coordinator.last_update_success,
        "state": coordinator.data.to_dict() if coordinator.data is not None else None,
        "library_version": LIBRARY_VERSION,
    }
