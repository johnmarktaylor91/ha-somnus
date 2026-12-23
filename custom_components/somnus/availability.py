"""Track how long a pad has been out of contact and raise a Repairs notice for it."""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Final

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN, ISSUE_UNREACHABLE, UNREACHABLE_NOTICE_AFTER

_OUTAGES_KEY: Final = f"{DOMAIN}_outages"
_POLLING_STATES: Final = (ConfigEntryState.LOADED, ConfigEntryState.SETUP_IN_PROGRESS)


@dataclass(frozen=True, slots=True)
class _Outage:
    """Start of an ongoing outage and the listener that ends it on unload."""

    started: float
    stop_watching: CALLBACK_TYPE


def _outages(hass: HomeAssistant) -> dict[str, _Outage]:
    """Return ongoing outages by entry ID.

    They live outside the coordinator because Home Assistant builds a new one for each
    setup retry, and a pad that is offline at startup never gets past those retries.
    """
    outages: dict[str, _Outage] = hass.data.setdefault(_OUTAGES_KEY, {})
    return outages


def unreachable_issue_id(entry_id: str) -> str:
    """Return the Repairs issue ID for a pad that is out of contact."""
    return f"{ISSUE_UNREACHABLE}_{entry_id}"


@callback
def async_note_contact(hass: HomeAssistant, entry_id: str) -> None:
    """End any outage for entry_id and clear its Repairs notice."""
    outage = _outages(hass).pop(entry_id, None)
    if outage is not None:
        outage.stop_watching()
        ir.async_delete_issue(hass, DOMAIN, unreachable_issue_id(entry_id))


@callback
def async_note_failed_poll(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Start or continue an outage, raising the Repairs notice once it has lasted long enough."""
    if entry.state not in _POLLING_STATES:
        return
    outages = _outages(hass)
    outage = outages.get(entry.entry_id)
    if outage is None:

        @callback
        def _end_on_unload() -> None:
            if entry.state is ConfigEntryState.NOT_LOADED:
                async_note_contact(hass, entry.entry_id)

        outages[entry.entry_id] = _Outage(
            started=time.monotonic(),
            stop_watching=entry.async_on_state_change(_end_on_unload),
        )
        return
    if time.monotonic() - outage.started < UNREACHABLE_NOTICE_AFTER.total_seconds():
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        unreachable_issue_id(entry.entry_id),
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_UNREACHABLE,
        translation_placeholders={"entry": entry.title},
    )
