"""Validate the distributed files using the schemas in the pinned HA harness."""

import json
from pathlib import Path
from typing import Any

from homeassistant.components.automation.config import AUTOMATION_BLUEPRINT_SCHEMA
from homeassistant.components.blueprint import Blueprint
from homeassistant.util.yaml import load_yaml_dict
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPONENT = ROOT / "custom_components" / "somnus"
BLUEPRINTS = ROOT / "blueprints" / "automation" / "somnus"
REQUIRED_BLUEPRINTS = {
    "bedtime_precool.yaml",
    "warm_wakeup.yaml",
    "away_off.yaml",
    "problem_notify.yaml",
}
RULES = frozenset(
    [
        "action-setup",
        "appropriate-polling",
        "brands",
        "common-modules",
        "config-flow",
        "config-flow-test-coverage",
        "dependency-transparency",
        "docs-actions",
        "docs-conditions",
        "docs-high-level-description",
        "docs-installation-instructions",
        "docs-removal-instructions",
        "docs-triggers",
        "entity-event-setup",
        "entity-unique-id",
        "has-entity-name",
        "runtime-data",
        "test-before-configure",
        "test-before-setup",
        "unique-config-entry",
        "action-exceptions",
        "config-entry-unloading",
        "docs-configuration-parameters",
        "docs-installation-parameters",
        "entity-unavailable",
        "integration-owner",
        "log-when-unavailable",
        "parallel-updates",
        "reauthentication-flow",
        "test-coverage",
        "devices",
        "diagnostics",
        "discovery",
        "discovery-update-info",
        "docs-data-update",
        "docs-examples",
        "docs-known-limitations",
        "docs-supported-devices",
        "docs-supported-functions",
        "docs-troubleshooting",
        "docs-use-cases",
        "dynamic-devices",
        "entity-category",
        "entity-device-class",
        "entity-disabled-by-default",
        "entity-translations",
        "exception-translations",
        "icon-translations",
        "reconfiguration-flow",
        "repair-issues",
        "stale-devices",
        "async-dependency",
        "inject-websession",
        "strict-typing",
    ]
)


def test_dhcp_matchers() -> None:
    matchers = json.loads((COMPONENT / "manifest.json").read_text())["dhcp"]
    expected = [
        {"hostname": "somnuslabsleeppad*"},  # Hostname only
        {"hostname": "mpy-esp32s3*"},  # Firmware default name; checked before it is offered
        {"registered_devices": True},
    ]
    assert len(matchers) == len(expected) and all(item in matchers for item in expected)


def test_required_blueprints_present() -> None:
    assert {p.name for p in BLUEPRINTS.glob("*.yaml")} >= REQUIRED_BLUEPRINTS


@pytest.mark.parametrize(
    "name", sorted(REQUIRED_BLUEPRINTS | {p.name for p in BLUEPRINTS.glob("*.yaml")})
)
def test_blueprint_schema(name: str) -> None:
    document = load_yaml_dict(BLUEPRINTS / name)
    Blueprint(
        document,
        path=name,
        expected_domain="automation",
        schema=AUTOMATION_BLUEPRINT_SCHEMA,
    )


def test_quality_scale_rules() -> None:
    rules = yaml.safe_load((COMPONENT / "quality_scale.yaml").read_text())["rules"]
    assert len(RULES) == 54
    assert set(rules) == RULES
    for name, value in rules.items():
        status = value["status"] if isinstance(value, dict) else value
        assert status in {"done", "exempt", "todo"}, name


def test_manifest_fields() -> None:
    manifest = json.loads((COMPONENT / "manifest.json").read_text())
    expected = {
        "domain": "somnus",
        "name": "Somnus Lab",
        "codeowners": ["@johnmarktaylor91"],
        "config_flow": True,
        "integration_type": "device",
        "iot_class": "local_polling",
        "requirements": [],
        "version": "0.2.0",
    }
    for key, value in expected.items():
        assert manifest[key] == value, key
    root_url = "https://github.com/johnmarktaylor91/ha-somnus"
    for key in ("documentation", "issue_tracker"):
        assert manifest[key] == root_url or manifest[key].startswith(root_url + "/")


def test_hacs_fields() -> None:
    hacs = json.loads((ROOT / "hacs.json").read_text())
    assert hacs["name"] == "Somnus Sleep Pad"
    assert hacs["homeassistant"] == "2026.11.0"
    assert hacs["render_readme"] is True


def key_paths(data: dict[str, Any]) -> set[tuple[str, ...]]:
    paths = {(key,) for key in data}
    for key, value in data.items():
        if isinstance(value, dict):
            paths.update((key, *path) for path in key_paths(value))
    return paths


def test_translation_keys() -> None:
    source = key_paths(json.loads((COMPONENT / "strings.json").read_text()))
    locales = list((COMPONENT / "translations").glob("*.json"))
    assert {"en", "de", "sv"} <= {path.stem for path in locales}
    assert source
    for path in locales:
        assert key_paths(json.loads(path.read_text())) == source, path.name
