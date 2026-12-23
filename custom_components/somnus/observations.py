"""DHCP observation tracking, persisted per-entry MAC evidence, and bind identity helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from homeassistant.config_entries import SOURCE_DHCP, ConfigEntry
from homeassistant.core import HomeAssistant, callback

from .const import CONF_LAST_SEEN_HOST, CONF_OBSERVED_MACS, DEFAULT_PORT, DOMAIN

_OBSERVATIONS_KEY: Final = f"{DOMAIN}_dhcp_observations"

type Endpoint = tuple[str, int]


@dataclass(slots=True)
class _Observations:
    """Latest observation sequence numbers and cached per-entry observed MACs."""

    sequence: int = 0
    arrivals: dict[str, int] = field(default_factory=dict)
    by_mac: dict[str, tuple[Endpoint, int]] = field(default_factory=dict)
    by_endpoint: dict[Endpoint, tuple[str, int]] = field(default_factory=dict)
    entry_seen_macs: dict[str, dict[str, str]] = field(default_factory=dict)


def _observations(hass: HomeAssistant) -> _Observations:
    """Return the shared observation store, creating it on first use."""
    store: _Observations | None = hass.data.get(_OBSERVATIONS_KEY)
    if store is None:
        store = _Observations()
        hass.data[_OBSERVATIONS_KEY] = store
    return store


@callback
def note_arrival(hass: HomeAssistant, mac: str) -> int:
    """Count a DHCP announcement of mac, so a slow check of an older one can be dropped."""
    arrivals = _observations(hass).arrivals
    arrivals[mac] = arrivals.get(mac, 0) + 1
    return arrivals[mac]


@callback
def is_latest_arrival(hass: HomeAssistant, mac: str, arrival: int) -> bool:
    """Return True if no newer DHCP announcement of mac has come in since arrival."""
    return _observations(hass).arrivals.get(mac) == arrival


@callback
def latest_dhcp_sequence(hass: HomeAssistant, mac: str) -> int | None:
    """Return the sequence number of the latest observation of mac, or None if never seen."""
    latest = _observations(hass).by_mac.get(mac)
    return None if latest is None else latest[1]


@callback
def record_dhcp_observation(hass: HomeAssistant, mac: str, endpoint: Endpoint) -> int:
    """Record that mac was announced at endpoint and return the observation's sequence number.

    Repeating the latest announcement of the same MAC at the same endpoint keeps its
    sequence number, so a pending discovery card stays valid across lease renewals.
    Any other pairing supersedes the earlier observations of both the MAC and the endpoint.
    """
    store = _observations(hass)
    latest = store.by_mac.get(mac)
    if latest is not None and is_current_dhcp_observation(hass, mac, endpoint, latest[1]):
        return latest[1]
    store.sequence += 1
    store.by_mac[mac] = (endpoint, store.sequence)
    store.by_endpoint[endpoint] = (mac, store.sequence)
    return store.sequence


@callback
def current_dhcp_sequence(hass: HomeAssistant, mac: str, endpoint: Endpoint) -> int | None:
    """Return the sequence number when (mac, endpoint) is latest for both, else None."""
    latest = _observations(hass).by_mac.get(mac)
    if latest is None or not is_current_dhcp_observation(hass, mac, endpoint, latest[1]):
        return None
    return latest[1]


@callback
def current_dhcp_mac(hass: HomeAssistant, endpoint: Endpoint) -> str | None:
    """Return the MAC currently observed at endpoint when latest for both, else None."""
    latest = _observations(hass).by_endpoint.get(endpoint)
    if latest is None or not is_current_dhcp_observation(hass, latest[0], endpoint, latest[1]):
        return None
    return latest[0]


@callback
def is_current_dhcp_observation(
    hass: HomeAssistant, mac: str, endpoint: Endpoint, sequence: int
) -> bool:
    """Return True when sequence is still the latest observation for both mac and endpoint."""
    store = _observations(hass)
    return store.by_mac.get(mac) == (endpoint, sequence) and store.by_endpoint.get(endpoint) == (
        mac,
        sequence,
    )


def with_observed_macs(
    data: Mapping[str, Any], observed_macs: Mapping[str, str] | None
) -> dict[str, Any]:
    """Return a copy of entry data with CONF_OBSERVED_MACS set when non-empty, else omitted."""
    updated = {k: v for k, v in data.items() if k != CONF_OBSERVED_MACS}
    if observed_macs:
        updated[CONF_OBSERVED_MACS] = dict(observed_macs)
    return updated


def _stored_observed_macs(entry: ConfigEntry) -> dict[str, str]:
    """Read validated per-IP observed MACs from entry.data, or empty if identified or absent."""
    if entry.unique_id is not None:
        return {}
    raw = entry.data.get(CONF_OBSERVED_MACS)
    if not isinstance(raw, Mapping):
        return {}
    return {
        host: mac for host, mac in raw.items() if isinstance(host, str) and isinstance(mac, str)
    }


@callback
def sync_entry_observed_macs(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, str]:
    """Restore or refresh the in-memory cache from entry's persisted observed MACs."""
    seen = _stored_observed_macs(entry)
    store = _observations(hass)
    if seen:
        store.entry_seen_macs[entry.entry_id] = seen
    else:
        store.entry_seen_macs.pop(entry.entry_id, None)
    return seen


@callback
def _cached_entry_observed_macs(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, str]:
    """Return cached observed MACs for entry, hydrating from entry.data when needed."""
    cached = _observations(hass).entry_seen_macs.get(entry.entry_id)
    if cached is not None:
        return cached
    return sync_entry_observed_macs(hass, entry)


@callback
def has_different_observed_mac(
    hass: HomeAssistant, entry: ConfigEntry, host: str, mac: str
) -> bool:
    """Return True when entry already observed a different MAC at host."""
    previous = _cached_entry_observed_macs(hass, entry).get(host)
    return previous is not None and previous != mac


@callback
def record_entry_observed_mac(hass: HomeAssistant, entry: ConfigEntry, host: str, mac: str) -> bool:
    """Record mac at host on entry; return True if a different MAC was previously observed."""
    seen = _cached_entry_observed_macs(hass, entry)
    previous = seen.get(host)
    if previous is not None and previous != mac:
        return True
    if previous != mac:
        updated = {**seen, host: mac}
        hass.config_entries.async_update_entry(entry, data=with_observed_macs(entry.data, updated))
        sync_entry_observed_macs(hass, entry)
    return False


@callback
def clear_entry_observed_macs(hass: HomeAssistant, entry_id: str) -> None:
    """Drop cached observed-MAC history when an entry is removed."""
    _observations(hass).entry_seen_macs.pop(entry_id, None)


@callback
def abort_discovery_cards(
    hass: HomeAssistant,
    host: str,
    *,
    mac: str | None = None,
    exclude_flow_id: str | None = None,
) -> None:
    """Abort open DHCP cards matching mac or host, except exclude_flow_id."""
    flow_manager = hass.config_entries.flow
    for card in flow_manager.async_progress_by_handler(
        DOMAIN, include_uninitialized=True, match_context={"source": SOURCE_DHCP}
    ):
        if card["flow_id"] == exclude_flow_id:
            continue
        ctx = card["context"]
        placeholders = ctx.get("title_placeholders")
        card_host = placeholders.get("host") if isinstance(placeholders, Mapping) else None
        if (mac is not None and ctx.get("unique_id") == mac) or card_host == host:
            flow_manager.async_abort(card["flow_id"])


@callback
def _collect_bind_identity(
    hass: HomeAssistant,
    target_ip: str,
    *,
    current_mac: str | None,
    stored_observed_macs: Mapping[str, str],
) -> tuple[str | None, dict[str, str]]:
    """Determine (assigned_mac, observed_macs) for an owner bind at target_ip.

    Only fresh current-run DHCP evidence may assign a new identity; stored comparison
    evidence is kept only for change detection at target_ip and never assigns a MAC.
    """
    if current_mac is not None:
        return current_mac, {}
    fresh_mac = current_dhcp_mac(hass, (target_ip, DEFAULT_PORT))
    if (
        fresh_mac is not None
        and hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, fresh_mac) is None
    ):
        return fresh_mac, {}
    evidence_mac = fresh_mac if fresh_mac is not None else stored_observed_macs.get(target_ip)
    return None, {target_ip: evidence_mac} if evidence_mac is not None else {}


@callback
def _retire_conflicting_dhcp_observations(
    hass: HomeAssistant, target_ip: str, bound_mac: str
) -> None:
    """Retire stored DHCP observations pairing target_ip with a different MAC."""
    store = _observations(hass)
    for endpoint, (obs_mac, _seq) in list(store.by_endpoint.items()):
        if endpoint[0] == target_ip and obs_mac != bound_mac:
            store.by_endpoint.pop(endpoint, None)
    for obs_mac, (endpoint, _seq) in list(store.by_mac.items()):
        if endpoint[0] == target_ip and obs_mac != bound_mac:
            store.by_mac.pop(obs_mac, None)


@callback
def _clear_conflicting_last_seen_hosts(hass: HomeAssistant, target_ip: str, bound_mac: str) -> None:
    """Clear stored last-seen suggestions for other entries pointing at target_ip."""
    for entry in hass.config_entries.async_entries(DOMAIN, include_ignore=False):
        if entry.unique_id != bound_mac and entry.data.get(CONF_LAST_SEEN_HOST) == target_ip:
            updated = {k: v for k, v in entry.data.items() if k != CONF_LAST_SEEN_HOST}
            hass.config_entries.async_update_entry(entry, data=updated)


@callback
def resolve_bind_identity(
    hass: HomeAssistant,
    target_ip: str,
    *,
    current_mac: str | None,
    entry: ConfigEntry | None = None,
    exclude_flow_id: str | None = None,
) -> tuple[str | None, dict[str, str]]:
    """Apply the shared owner-bind identity rule and dismiss occupied-address cards.

    Keep an entry's existing MAC unchanged and retire any stored DHCP observation or
    last-seen suggestion pairing target_ip with a different MAC without recording the
    owner's input as a new DHCP announcement. When the entry has no MAC and target_ip
    has a current DHCP MAC that no other entry holds, claim that MAC and clear comparison
    evidence. Otherwise retain the current-run DHCP MAC (or stored comparison evidence for
    target_ip when no fresh observation exists), discarding evidence for any address the
    owner left. Stored comparison evidence never assigns an identity. In all cases, dismiss
    any open discovery card that can no longer be configured at target_ip or the assigned MAC.
    """
    if current_mac is not None:
        _retire_conflicting_dhcp_observations(hass, target_ip, current_mac)
        _clear_conflicting_last_seen_hosts(hass, target_ip, current_mac)
    stored_observed_macs = _stored_observed_macs(entry) if entry is not None else {}
    assigned_mac, observed_macs = _collect_bind_identity(
        hass,
        target_ip,
        current_mac=current_mac,
        stored_observed_macs=stored_observed_macs,
    )
    abort_discovery_cards(
        hass,
        target_ip,
        mac=assigned_mac,
        exclude_flow_id=exclude_flow_id,
    )
    return assigned_mac, observed_macs
