"""Load the operator-managed check catalog used on both sides."""

import json
from pathlib import Path

from .engine import validate_catalog


def unique_properties(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON object has duplicate properties")
        result[key] = value
    return result


def load_catalog(path: Path) -> dict[str, list[str]]:
    with path.open(encoding="utf-8") as stream:
        catalog = json.load(stream, object_pairs_hook=unique_properties)
    validate_catalog(catalog)
    return catalog
