"""Load operator settings and the approved check catalog."""

import json
import os
import tomllib
from pathlib import Path

from .engine import validate_catalog

DEFAULT_TURNS = 36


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


def validate_response_limit(value, source: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{source} must be a positive integer.")
    return value


def response_limit(override: int | None = None) -> int:
    """Resolve the main request budget from the CLI, environment, or operator config."""
    if override is not None:
        return validate_response_limit(override, "--max-turns")
    if (raw := os.getenv("H2_MAX_TURNS")) is not None:
        try:
            value = int(raw)
        except ValueError:
            raise ValueError("H2_MAX_TURNS must be a positive integer.") from None
        return validate_response_limit(value, "H2_MAX_TURNS")

    explicit = os.getenv("H2_CONFIG")
    directory = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")
    path = (
        Path(explicit).expanduser()
        if explicit
        else directory / "harness2" / "config.toml"
    )
    try:
        with path.open("rb") as stream:
            config = tomllib.load(stream)
    except FileNotFoundError:
        if explicit:
            raise ValueError(f"Harness² config file does not exist at {path}") from None
        return DEFAULT_TURNS
    except (OSError, ValueError) as exc:
        raise ValueError(f"Could not read Harness² TOML config at {path}") from exc
    runtime = config.get("runtime", {})
    if (
        set(config) - {"runtime"}
        or not isinstance(runtime, dict)
        or set(runtime) - {"max_turns"}
    ):
        raise ValueError(
            f"Expected a [runtime] table with optional max_turns in {path}"
        )
    return validate_response_limit(
        runtime.get("max_turns", DEFAULT_TURNS), f"runtime.max_turns in {path}"
    )
