"""Load operator settings and the approved check catalog."""

import json
import math
import os
import re
import tomllib
from pathlib import Path

from .engine import validate_catalog

_ENVIRONMENT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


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


def _read_config() -> tuple[dict | None, Path | None]:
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
        return None, None
    except (OSError, ValueError) as exc:
        raise ValueError(f"Could not read Harness² TOML config at {path}") from exc
    if not isinstance(config, dict):
        raise ValueError(f"Expected a TOML table in {path}")
    unknown = set(config) - {"runtime", "checks"}
    runtime = config.get("runtime", {})
    checks = config.get("checks", {})
    if (
        unknown
        or not isinstance(runtime, dict)
        or set(runtime) - {"max_turns"}
        or not isinstance(checks, dict)
        or set(checks) - {"timeout", "plan_timeout", "env"}
    ):
        raise ValueError(
            f"Expected optional [runtime] and [checks] tables in {path}"
        )
    return config, path


def response_limit(override: int | None = None) -> int | None:
    """Resolve the main request budget from the CLI, environment, or operator config."""
    if override is not None:
        return validate_response_limit(override, "--max-turns")
    if (raw := os.getenv("H2_MAX_TURNS")) is not None:
        try:
            value = int(raw)
        except ValueError:
            raise ValueError("H2_MAX_TURNS must be a positive integer.") from None
        return validate_response_limit(value, "H2_MAX_TURNS")

    config, path = _read_config()
    if config is None or path is None:
        return None
    runtime = config.get("runtime", {})
    if "max_turns" not in runtime:
        return None
    return validate_response_limit(runtime["max_turns"], f"runtime.max_turns in {path}")


def _positive_timeout(value: object, source: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"{source} must be a positive number of seconds.")
    return float(value)


def _environment_name(name: object, source: str) -> str:
    if not isinstance(name, str) or not _ENVIRONMENT_NAME.fullmatch(name):
        raise ValueError(f"{source} has an invalid environment variable name.")
    return name


def _environment_value(value: object, source: str) -> str:
    if not isinstance(value, str) or "\0" in value:
        raise ValueError(f"{source} must be a string without NUL characters.")
    return value


def _timeout_setting(environment: str, default: float) -> float:
    if (raw := os.getenv(environment)) is not None:
        try:
            value = float(raw)
        except ValueError:
            raise ValueError(
                f"{environment} must be a positive number of seconds."
            ) from None
        return _positive_timeout(value, environment)
    return default


def check_settings(
    *, timeout: float = 120.0, plan_timeout: float = 600.0
) -> tuple[float, float, dict[str, str]]:
    """Resolve per-check/plan timeouts and extra environment from env or config."""
    per_check = _timeout_setting("H2_CHECK_TIMEOUT", timeout)
    per_plan = _timeout_setting("H2_PLAN_TIMEOUT", plan_timeout)
    config, path = _read_config()
    if config is None or path is None:
        return per_check, per_plan, {}
    checks = config.get("checks", {})
    if "timeout" in checks:
        if os.getenv("H2_CHECK_TIMEOUT") is None:
            per_check = _positive_timeout(
                checks["timeout"], f"checks.timeout in {path}"
            )
    if "plan_timeout" in checks:
        if os.getenv("H2_PLAN_TIMEOUT") is None:
            per_plan = _positive_timeout(
                checks["plan_timeout"], f"checks.plan_timeout in {path}"
            )
    extra: dict[str, str] = {}
    if "env" in checks:
        table = checks["env"]
        if not isinstance(table, dict):
            raise ValueError(f"checks.env in {path} must be a table")
        for name, value in table.items():
            extra[_environment_name(name, f"checks.env in {path}")] = (
                _environment_value(value, f"checks.env.{name} in {path}")
            )
    return per_check, per_plan, extra
