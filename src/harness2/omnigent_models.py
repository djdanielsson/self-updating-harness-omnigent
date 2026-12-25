"""Shared Omnigent model choices. Only the runner owns the model allowlist."""

import os

from .models import configured_models


def model_rows():
    from omnigent.models.model_override import validate_model_override

    default = os.environ.get("H2_MODEL")
    rows = []
    for model in configured_models():
        try:
            if validate_model_override(model) != model or model.lower() in {
                "reset",
                "off",
                "default",
            }:
                continue
        except ValueError:
            continue
        rows.append({"id": model, "displayName": model, "isDefault": model == default})
    return rows


def select_model(value):
    choices = [row["id"] for row in model_rows()]
    if value == "default":
        value = os.environ.get("H2_MODEL")
    elif value not in choices and value.isdecimal() and len(value) < 6:
        index = int(value) - 1
        if 0 <= index < len(choices):
            return choices[index]
    if value not in choices:
        raise ValueError(
            "Model unavailable. Use /models to see H2_MODEL and H2_ALLOWED_MODELS."
        )
    return value
