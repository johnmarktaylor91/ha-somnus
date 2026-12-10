"""Generate or verify agent/catalogue.json from agent/catalogue.yaml."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

DEFAULT_DIR = Path(__file__).resolve().parent
DEFAULT_YAML = DEFAULT_DIR / "catalogue.yaml"
DEFAULT_JSON = DEFAULT_DIR / "catalogue.json"


def load_yaml_catalogue(yaml_path: Path) -> dict[str, Any]:
    """Load the YAML catalogue file using PyYAML."""
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError as err:
        raise RuntimeError("PyYAML is required to sync catalogue.yaml to catalogue.json.") from err

    raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected mapping at root of {yaml_path}")
    return raw


def render_catalogue_json(data: dict[str, Any]) -> str:
    """Serialize catalogue mapping to canonical formatted JSON."""
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def sync_catalogue(yaml_path: Path, json_path: Path, *, check: bool) -> bool:
    """Write or check that json_path matches yaml_path. Returns True if in sync."""
    data = load_yaml_catalogue(yaml_path)
    expected = render_catalogue_json(data)
    if check:
        if not json_path.exists():
            return False
        return json_path.read_text(encoding="utf-8") == expected
    json_path.write_text(expected, encoding="utf-8")
    return True


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for syncing or checking catalogue.json."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--yaml", type=Path, default=DEFAULT_YAML, help="Source YAML path")
    parser.add_argument("--json", type=Path, default=DEFAULT_JSON, help="Target JSON path")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Exit non-zero if catalogue.json is out of sync with catalogue.yaml",
    )
    args = parser.parse_args(argv)
    try:
        in_sync = sync_catalogue(args.yaml, args.json, check=args.check)
    except (OSError, RuntimeError, ValueError) as err:
        sys.stderr.write(f"Error: {err}\n")
        return 1
    if args.check and not in_sync:
        sys.stderr.write(
            f"{args.json} is out of sync with {args.yaml}. Run agent/sync_catalogue.py.\n"
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
