"""Fixtures for tests that drive Home Assistant's real DHCP watchers."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from ipaddress import ip_address
from types import ModuleType
from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant
import pytest


@contextmanager
def real_dhcp_watcher(hass: HomeAssistant) -> Iterator[Any]:
    """Yield Home Assistant's real DHCP watcher, with rediscovery after entry removal running.

    No packet capture or network scan runs: only the imports of those optional backends are
    replaced, and the stdlib parses the test addresses. The matching, the per-MAC
    last-address comparison and the removal handler are Home Assistant's own.
    """
    modules = {
        name: ModuleType(name)
        for name in ("aiodhcpwatcher", "aiodiscover", "aiodiscover.discovery", "cached_ipaddress")
    }
    vars(modules["aiodiscover"]).update(DiscoverHosts=object)
    for key in ("HOSTNAME", "IP_ADDRESS", "MAC_ADDRESS"):
        setattr(modules["aiodiscover.discovery"], key, key.lower())
    vars(modules["cached_ipaddress"]).update(cached_ip_addresses=ip_address)
    with patch.dict("sys.modules", modules):
        from homeassistant.components.dhcp import (
            RediscoveryWatcher,
            WatcherBase,
            async_index_integration_matchers,
        )
        from homeassistant.components.dhcp.models import DHCPData
    matchers = async_index_integration_matchers(
        [
            {"domain": "somnus", "hostname": "somnuslabsleeppad*"},
            {"domain": "somnus", "registered_devices": True},
        ]
    )
    data = DHCPData(integration_matchers=matchers)
    rediscovery = RediscoveryWatcher(hass, data)
    rediscovery.async_start()
    try:
        yield WatcherBase(hass, data)
    finally:
        rediscovery.async_stop()


@pytest.fixture
def dhcp_watcher(hass: HomeAssistant) -> Iterator[Any]:
    """Fixture providing Home Assistant's real DHCP watcher for the test hass instance."""
    with real_dhcp_watcher(hass) as watcher:
        yield watcher
