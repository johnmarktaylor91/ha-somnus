"""Repairs flow for a Somnus Sleep Pad whose control is paused."""

from __future__ import annotations

from typing import Any

from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant

from .config_flow import (
    async_remove_entry_at_generation,
    async_validate_and_rebind_entry,
    build_address_schema,
    current_last_seen_observation,
)
from .const import CONF_ADDRESS_SUSPENDED, DEFAULT_PORT, parse_ip_endpoint
from .coordinator import get_endpoint_generation


class PausedPadRepairFlow(RepairsFlow):
    """Let the owner confirm a paused pad's address or remove a gone pad."""

    _suggested_mac: str = ""
    _suggested_host: str = ""
    _suggested_sequence: int = 0
    _entry_generation: int = 0

    def __init__(self, entry_id: str) -> None:
        """Remember the paused config entry ID."""
        self._entry_id = entry_id

    def _entry(self) -> ConfigEntry | None:
        """Return the paused config entry, or None if it was already removed."""
        return self.hass.config_entries.async_get_entry(self._entry_id)

    def _entry_changed(self, entry: ConfigEntry) -> bool:
        """Return True when entry's generation differs from when the step was shown."""
        return get_endpoint_generation(self.hass, entry.entry_id) != self._entry_generation

    def _show_enter_address_form(
        self,
        entry: ConfigEntry,
        *,
        host: str | None = None,
        port: int | None = None,
        errors: dict[str, str] | None = None,
    ) -> RepairsFlowResult:
        """Record the entry's current generation and display the address-entry form."""
        self._entry_generation = get_endpoint_generation(self.hass, entry.entry_id)
        form_port = int(entry.data.get(CONF_PORT, DEFAULT_PORT)) if port is None else port
        return self.async_show_form(
            step_id="enter_address",
            data_schema=build_address_schema(host, form_port),
            description_placeholders={"entry": entry.title},
            errors=errors or {},
        )

    def _resolve_changed_entry(self) -> RepairsFlowResult:
        """Close if removed, abort if no longer paused, else show a fresh address form."""
        entry = self._entry()
        if entry is None:
            return self.async_create_entry(data={})
        if not entry.data.get(CONF_ADDRESS_SUSPENDED):
            return self.async_abort(reason="entry_changed")
        return self._show_enter_address_form(entry, errors={"base": "entry_changed"})

    def _after_probe_error(self, error: str, *, host: str | None, port: int) -> RepairsFlowResult:
        """Show the address form after a failed probe, unless the entry changed or vanished."""
        entry = self._entry()
        if entry is None or self._entry_changed(entry):
            return self._resolve_changed_entry()
        return self._show_enter_address_form(entry, host=host, port=port, errors={"base": error})

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """Offer the owner's choices for a paused entry."""
        entry = self._entry()
        if entry is None:
            return self.async_create_entry(data={})
        self._entry_generation = get_endpoint_generation(self.hass, entry.entry_id)
        suggestion = current_last_seen_observation(self.hass, entry)
        if suggestion is not None:
            self._suggested_mac, self._suggested_host, self._suggested_sequence = suggestion
            options = ["use_last_seen", "enter_address", "remove"]
        else:
            self._suggested_mac = ""
            self._suggested_host = ""
            self._suggested_sequence = 0
            options = ["enter_address", "remove"]
        return self.async_show_menu(
            step_id="init",
            menu_options=options,
            description_placeholders={
                "entry": entry.title,
                "last_seen_host": self._suggested_host,
            },
        )

    async def async_step_use_last_seen(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Resume the entry at the pinned address where DHCP last saw its MAC."""
        entry = self._entry()
        if entry is None:
            return self.async_create_entry(data={})
        port = int(entry.data.get(CONF_PORT, DEFAULT_PORT))
        expected = (self._suggested_mac, self._suggested_host, self._suggested_sequence)
        error, abort_reason = await async_validate_and_rebind_entry(
            self.hass,
            entry,
            self._suggested_host,
            port,
            expected_observation=expected,
            expected_generation=self._entry_generation,
        )
        if abort_reason is not None:
            return self.async_abort(reason=abort_reason)
        if error is not None:
            return self._after_probe_error(error, host=None, port=port)
        return self.async_create_entry(data={})

    async def async_step_enter_address(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Prompt the owner for the pad's host and port and validate as Reconfigure does."""
        entry = self._entry()
        if entry is None:
            return self.async_create_entry(data={})
        if self._entry_changed(entry):
            return self._resolve_changed_entry()
        if user_input is None:
            return self._show_enter_address_form(entry)

        raw_host = str(user_input[CONF_HOST]).strip()
        port = int(user_input[CONF_PORT])
        try:
            host, port = parse_ip_endpoint(raw_host, port)
        except ValueError:
            return self._show_enter_address_form(
                entry, host=raw_host, port=port, errors={CONF_HOST: "invalid_ip"}
            )
        error, abort_reason = await async_validate_and_rebind_entry(
            self.hass,
            entry,
            host,
            port,
            expected_generation=self._entry_generation,
        )
        if abort_reason == "entry_changed":
            return self._resolve_changed_entry()
        if abort_reason is not None:
            return self.async_abort(reason=abort_reason)
        if error is None:
            return self.async_create_entry(data={})
        return self._after_probe_error(error, host=host, port=port)

    async def async_step_remove(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Remove the paused entry only if its state has not changed since the menu opened."""
        abort_reason = await async_remove_entry_at_generation(
            self.hass,
            self._entry_id,
            expected_generation=self._entry_generation,
        )
        if abort_reason is not None:
            return self.async_abort(reason=abort_reason)
        return self.async_create_entry(data={})


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Create the fix flow for a paused-pad Repairs issue."""
    return PausedPadRepairFlow(str((data or {})["entry_id"]))
