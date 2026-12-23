"""Model choices and thinking levels available to this runner.

The terminal's ``/model`` picker reads its options from here rather than a
fixed list: the current model, ``H2_MODEL``, ``H2_ALLOWED_MODELS`` and whatever
the configured inference endpoint advertises. Thinking levels come from the
provider adapter's vocabulary and can be narrowed per model with
``H2_MODEL_EFFORTS``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping

from .provider import REASONING_EFFORTS, provider_reasoning_efforts

DEFAULT_THINKING = "default"
MAX_MODEL_LENGTH = 256
THINKING_HINTS = {
    "default": "Use the runner default",
    "none": "Disable reasoning",
    "minimal": "Shortest reasoning",
    "low": "Light reasoning",
    "medium": "Balanced reasoning",
    "high": "Deep reasoning",
    "xhigh": "Extra-deep reasoning",
    "max": "Maximum reasoning",
}


def _env(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def valid_model_id(model: object) -> bool:
    """Whether a value is a usable model ID for this runtime."""
    return (
        isinstance(model, str)
        and bool(model.strip())
        and len(model) <= MAX_MODEL_LENGTH
        and model.isprintable()
    )


def configured_models(
    current: str | None = None, *, environ: Mapping[str, str] | None = None
) -> list[str]:
    """Model IDs named by the runner configuration, current selection first."""
    env = _env(environ)
    found: list[str] = []
    for candidate in (
        current,
        env.get("H2_MODEL"),
        *env.get("H2_ALLOWED_MODELS", "").split(),
    ):
        if valid_model_id(candidate) and candidate not in found:
            found.append(candidate)
    return found


def allowed_models(*, environ: Mapping[str, str] | None = None) -> set[str] | None:
    """The configured allowlist, or None when the runner does not restrict models."""
    raw = [
        model
        for model in _env(environ).get("H2_ALLOWED_MODELS", "").split()
        if valid_model_id(model)
    ]
    return set(raw) or None


def is_model_allowed(
    model_id: str,
    current: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Whether *model_id* may be selected, honoring ``H2_ALLOWED_MODELS``.

    The current model and ``H2_MODEL`` stay allowed even when the operator's
    list omits them, matching the Omnigent adapter's treatment of the default.
    """
    allowed = allowed_models(environ=environ)
    if allowed is None:
        return True
    env = _env(environ)
    return model_id in allowed or model_id in {current, env.get("H2_MODEL")}


def model_options(
    current: str | None = None,
    discovered: Iterable[str] = (),
    *,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Merge configured and endpoint-discovered IDs, applying the allowlist."""
    options = configured_models(current, environ=environ)
    allowed = allowed_models(environ=environ)
    for model in discovered:
        if (
            valid_model_id(model)
            and model not in options
            and (allowed is None or model in allowed)
        ):
            options.append(model)
    return options


def _configured_levels(raw: str | None, model_id: str) -> frozenset[str] | None:
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("Invalid H2_MODEL_EFFORTS JSON") from None
    if isinstance(value, list):
        selected = value
    elif isinstance(value, dict):
        selected = value.get(model_id, value.get("*"))
    else:
        raise ValueError("H2_MODEL_EFFORTS must be a list or an object")
    if selected is None:
        return None
    if not isinstance(selected, list) or not all(
        isinstance(level, str) for level in selected
    ):
        raise ValueError("H2_MODEL_EFFORTS levels must be strings")
    unknown = sorted(set(selected) - set(REASONING_EFFORTS))
    if unknown:
        raise ValueError(f"Unsupported thinking level in H2_MODEL_EFFORTS: {unknown[0]}")
    return frozenset(selected)


def thinking_levels(
    model_id: str, provider: str | None = None, *, environ: Mapping[str, str] | None = None
) -> tuple[str, ...]:
    """Levels the harness forwards for this provider, optionally narrowed per model.

    The provider adapter decides the base vocabulary. ``H2_MODEL_EFFORTS`` may
    be a JSON list for every model or an object keyed by model ID (``"*"`` is
    the fallback), so a deployment can hide levels a model rejects.
    """
    env = _env(environ)
    levels = provider_reasoning_efforts(
        provider if provider is not None else env.get("H2_PROVIDER", "chat")
    )
    configured = _configured_levels(env.get("H2_MODEL_EFFORTS"), model_id)
    if configured is not None:
        levels = tuple(level for level in levels if level in configured)
    return tuple(level for level in REASONING_EFFORTS if level in levels)


def thinking_options(
    model_id: str,
    provider: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """The thinking picker's entries: the runner default plus supported levels."""
    return (DEFAULT_THINKING, *thinking_levels(model_id, provider, environ=environ))
