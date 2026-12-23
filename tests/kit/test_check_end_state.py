"""Tests for e2e/check_end_state.py version checks."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
E2E_DIR = REPO_ROOT / "e2e"


@pytest.fixture
def check_end_state_module(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Import e2e/check_end_state.py with e2e/ temporarily on sys.path."""
    monkeypatch.syspath_prepend(str(E2E_DIR))
    return importlib.import_module("check_end_state")


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("2026.11.0", True),
        ("2026.11.4", True),
        ("2026.11", True),
        ("2026.11.0b1", True),
        ("2026.11.0.dev20261001", True),
        ("2026.10.4", False),
        ("2026.12.2", True),
        ("2027.1.0", True),
        ("2026.9.9", False),
        ("2025.12.5", False),
        ("", False),
        ("unknown", False),
        ("2026", False),
        ("2026.11x", False),
        ("v2026.11.0", False),
    ],
)
def test_is_supported_ha_version(
    check_end_state_module: ModuleType, version: str, expected: bool
) -> None:
    assert check_end_state_module._is_supported_ha_version(version) is expected


def test_main_accepts_newer_ha_and_rejects_older_ha(
    check_end_state_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    single_states = [
        {"entity_id": eid, "state": "off", "attributes": {}}
        for eid in check_end_state_module.SINGLE_ENTITIES
    ]

    def run_with_version(version: str) -> tuple[int, dict[str, Any]]:
        def fake_http_json(
            base_url: str, path: str, *, token: str | None = None
        ) -> tuple[int, Any]:
            if path == "/api/config":
                return 200, {"version": version}
            if path == "/api/states":
                return 200, single_states
            raise AssertionError(f"Unexpected path: {path}")

        monkeypatch.setenv("HA_TOKEN", "test-token")
        monkeypatch.setattr(check_end_state_module, "http_json", fake_http_json)
        monkeypatch.setattr(
            check_end_state_module,
            "_check_config_entries",
            lambda _u, _t: (True, [{"entry_id": "e1", "state": "loaded", "title": "Somnus"}]),
        )
        rc = check_end_state_module.main(["--ha-url", "http://127.0.0.1:8123"])
        out = capsys.readouterr().out
        return rc, json.loads(out)

    rc_ok, payload_ok = run_with_version("2026.12.0")
    assert rc_ok == 0
    assert payload_ok["ok"] is True
    assert payload_ok["ha_version"] == "2026.12.0"
    assert payload_ok["failures"] == []

    rc_old, payload_old = run_with_version("2026.10.4")
    assert rc_old == 1
    assert payload_old["ok"] is False
    assert any("2026.11 or newer" in msg for msg in payload_old["failures"])
