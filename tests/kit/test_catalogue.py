"""Tests for agent/catalogue.yaml schema, bundled blueprint refs, and JSON sync."""

from __future__ import annotations

import builtins
import json
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import yaml

from agent.somnus_survey import load_catalogue
from agent.sync_catalogue import (
    DEFAULT_JSON,
    DEFAULT_YAML,
    load_yaml_catalogue,
    render_catalogue_json,
    sync_catalogue,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
ALLOWED_SOMNUS_ROLES = {"climate", "climate_dual", "temperature", "water_low", "fault"}
ALLOWED_REQ_KEYS = {
    "slot",
    "description",
    "domain",
    "device_class",
    "unit",
    "attributes",
    "area_keywords",
    "name_keywords",
    "exclude_entity_ids",
    "min_count",
}
REQUIRED_ENTRY_KEYS = {
    "id",
    "title",
    "what_it_does",
    "requires",
    "optional",
    "somnus_entities",
    "default_enabled",
    "undo",
    "needs_v0_2",
}


def _load_entries() -> list[dict[str, Any]]:
    data = load_yaml_catalogue(DEFAULT_YAML)
    entries = data.get("entries")
    assert isinstance(entries, list)
    return entries


def test_catalogue_has_at_least_fifteen_unique_entries() -> None:
    entries = _load_entries()
    assert len(entries) >= 15
    ids = [str(e["id"]) for e in entries]
    assert len(ids) == len(set(ids)), "Duplicate entry IDs in catalogue.yaml"
    assert "heart_rate_wind_down" not in ids
    assert "readiness_aware_bed" not in ids


def test_catalogue_covers_all_bundled_blueprints() -> None:
    entries = _load_entries()
    bp_dir = REPO_ROOT / "blueprints" / "automation" / "somnus"
    disk_blueprints = {str(p.relative_to(REPO_ROOT)) for p in bp_dir.glob("*.yaml")}
    catalogue_blueprints = {str(e["blueprint"]) for e in entries if e.get("blueprint")}
    assert disk_blueprints, "Expected bundled blueprints in repository"
    assert disk_blueprints <= catalogue_blueprints


def test_catalogue_entry_schema_and_templates() -> None:
    entries = _load_entries()
    has_v0_2 = False
    for entry in entries:
        missing_keys = REQUIRED_ENTRY_KEYS - set(entry.keys())
        assert not missing_keys, f"{entry.get('id')}: missing keys {missing_keys}"
        assert entry["default_enabled"] is False
        assert isinstance(entry["needs_v0_2"], bool)
        if entry["needs_v0_2"]:
            has_v0_2 = True

        undo = entry["undo"]
        assert isinstance(undo, str) and undo.strip() and "\n" not in undo.strip()

        somnus_roles = entry["somnus_entities"]
        assert isinstance(somnus_roles, list) and len(somnus_roles) >= 1
        assert set(somnus_roles) <= ALLOWED_SOMNUS_ROLES

        has_bp = bool(entry.get("blueprint"))
        has_tpl = bool(entry.get("automation_template"))
        assert has_bp or has_tpl, f"{entry['id']} needs blueprint or automation_template"

        if has_bp:
            bp_path = REPO_ROOT / str(entry["blueprint"])
            assert bp_path.is_file(), f"Missing blueprint file: {bp_path}"

        if has_tpl:
            tpl_yaml = yaml.safe_load(str(entry["automation_template"]))
            assert isinstance(tpl_yaml, dict), f"{entry['id']} template must parse as mapping"
            assert tpl_yaml.get("initial_state") is False
            assert "alias" in tpl_yaml
            assert "triggers" in tpl_yaml
            assert "actions" in tpl_yaml

        for field_name in ("requires", "optional"):
            items = entry[field_name]
            assert isinstance(items, list)
            for req in items:
                assert isinstance(req, dict)
                assert "slot" in req and "description" in req and "domain" in req
                unknown = set(req.keys()) - ALLOWED_REQ_KEYS
                assert not unknown, f"{entry['id']}.{field_name}: unknown keys {unknown}"

    assert has_v0_2, "Expected at least one needs_v0_2 entry"


def test_catalogue_json_is_in_sync_with_yaml() -> None:
    assert DEFAULT_JSON.is_file(), "agent/catalogue.json must exist"
    assert sync_catalogue(DEFAULT_YAML, DEFAULT_JSON, check=True)
    yaml_data = load_yaml_catalogue(DEFAULT_YAML)
    json_data = json.loads(DEFAULT_JSON.read_text(encoding="utf-8"))
    assert json_data == yaml_data
    assert DEFAULT_JSON.read_text(encoding="utf-8") == render_catalogue_json(yaml_data)


def test_load_catalogue_falls_back_to_json_without_pyyaml(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "yaml":
            raise ImportError("simulated missing PyYAML")
        return real_import(name, *args, **kwargs)

    with mock.patch("builtins.__import__", side_effect=fake_import):
        data, source = load_catalogue(DEFAULT_YAML)

    assert source.endswith("catalogue.json")
    assert isinstance(data.get("entries"), list)
    assert len(data["entries"]) >= 15
