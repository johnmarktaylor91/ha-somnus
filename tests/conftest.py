"""Shared pytest configuration and fixtures."""

from __future__ import annotations

import pytest

# Import the repository's custom_components first. Home Assistant's test harness puts
# its own testing_config directory at the front of sys.path when hass starts, and
# its custom_components package would otherwise shadow this repository's.
import custom_components  # noqa: F401

pytest_plugins = ["somnus_fake.pytest_plugin"]


@pytest.fixture(autouse=True)
def _enable_sockets_for_fake_suite(request: pytest.FixtureRequest) -> None:
    """Allow localhost sockets for the unmodified tests/fake suite."""
    if "fake" in request.path.parts:
        request.getfixturevalue("socket_enabled")
