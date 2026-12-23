"""Constants for the Somnus Lab integration."""

from __future__ import annotations

from datetime import timedelta
import ipaddress
import logging
import re
from typing import Final

DOMAIN: Final = "somnus"

CONF_ZONE_MODE: Final = "zone_mode"
CONF_ADDRESS_SUSPENDED: Final = "address_suspended"
CONF_LAST_SEEN_HOST: Final = "last_seen_host"
CONF_OBSERVED_MACS: Final = "observed_macs"

DEFAULT_NAME: Final = "Somnus Sleep Pad"
DEFAULT_PORT: Final = 8080

MANUFACTURER: Final = "Somnus Lab"
MODEL: Final = "Sleep Pad"

SCAN_INTERVAL: Final = timedelta(seconds=30)
UNREACHABLE_NOTICE_AFTER: Final = timedelta(minutes=60)

# Fahrenheit limits shown by the Somnus app, just inside the pad's own 12.0 to 42.3 C.
APP_MIN_F: Final = 54
APP_MAX_F: Final = 108

# Some pads announce themselves under the default name of their Wi-Fi firmware, which
# other devices share, so a device found by this name is checked before it is offered.
GENERIC_HOSTNAME: Final = "mpy-esp32s3"

ISSUE_WATER_LOW: Final = "water_low"
ISSUE_DEVICE_FAULT: Final = "device_fault"
ISSUE_UNREACHABLE: Final = "unreachable"
ISSUE_ADDRESS_SUSPENDED: Final = "address_suspended"
ISSUE_MULTIPLE_PADS: Final = "multiple_pads_need_fixed_addresses"
LEGACY_ISSUE_DUPLICATE_ENDPOINT: Final = "duplicate_endpoint"
LEGACY_ISSUE_AMBIGUOUS_HOSTNAME: Final = "ambiguous_hostname"
REPAIR_POLL_THRESHOLD: Final = 2

LOGGER = logging.getLogger(__package__)


def address_suspended_issue_id(entry_id: str) -> str:
    """Return the Repairs issue ID for a config entry with a paused address."""
    return f"{ISSUE_ADDRESS_SUSPENDED}_{entry_id}"


_IPV6_SCOPE_RE: Final = re.compile(r"[A-Za-z0-9._~-]+")


def parse_ip_address(raw_host: object) -> str:
    """Validate and canonicalize an IPv4 or IPv6 literal, raising ValueError otherwise."""
    if not isinstance(raw_host, str):
        raise ValueError(f"Expected IP address string, got {raw_host!r}")
    cleaned = raw_host.strip()
    is_bracketed = cleaned.startswith("[") and cleaned.endswith("]")
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address = (
        ipaddress.IPv6Address(cleaned[1:-1]) if is_bracketed else ipaddress.ip_address(cleaned)
    )
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return addr.ipv4_mapped.compressed
        if addr.scope_id is not None and not _IPV6_SCOPE_RE.fullmatch(addr.scope_id):
            raise ValueError(f"Invalid IPv6 zone identifier: {raw_host!r}")
    return addr.compressed


def parse_ip_endpoint(raw_host: object, raw_port: object) -> tuple[str, int]:
    """Validate and canonicalize an (IP literal, TCP port) pair, raising ValueError otherwise."""
    ip = parse_ip_address(raw_host)
    if isinstance(raw_port, bool) or not isinstance(raw_port, int) or not (1 <= raw_port <= 65535):
        raise ValueError(f"Invalid port: {raw_port!r}")
    return (ip, raw_port)
