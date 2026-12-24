"""Opt-in inference profiles. Credentials never follow a URL change."""

import json
import os
import re
import shutil
from importlib.metadata import version
from pathlib import Path

from .config import unique_properties
from .endpoint import http_url
from .models import is_model_allowed
from .provider import ChatModel, InferenceUnavailable, ProviderError, list_models
from .provider_protocols import valid_model_id


class Fallback:
    """Switch once per task, only before a failed request produces output."""

    def __init__(self, primary, backup, notify):
        self.model = primary
        self.backup = backup
        self.notify = notify
        limits = [
            m.context_window for m in (primary, backup) if type(m.context_window) is int
        ]
        self.context_window = min(limits, default=None)

    @property
    def last_usage(self):
        return self.model.last_usage

    async def __call__(self, messages, tools):
        try:
            return await self.model(messages, tools)
        except InferenceUnavailable:
            if self.model is self.backup:
                raise
            self.model = self.backup
            self.notify()
            return await self.model(messages, tools)


def profiles(filename, workspace):
    if not filename:
        return {}
    path = Path(filename).expanduser().resolve(strict=True)
    if (
        path.is_relative_to(workspace)
        or not path.is_file()
        or path.stat().st_size > 65536
    ):
        raise ValueError(
            "Keep the provider profiles file outside the checkout and under 64 KiB."
        )
    data = json.loads(
        path.read_text(encoding="utf-8"), object_pairs_hook=unique_properties
    )
    if not isinstance(data, dict) or "default" in data:
        raise ValueError("Provide named profiles. The name default is reserved.")
    for key, record in data.items():
        if (
            not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", key)
            or not isinstance(record, dict)
            or set(record) - {"base_url", "provider", "model", "key_env"}
            or record.get("provider")
            not in ("chat", "anthropic", "ollama", "responses")
            or not valid_model_id(record.get("model"))
            or not is_model_allowed(record["model"])
            or (
                "key_env" in record
                and (
                    not isinstance(record["key_env"], str)
                    or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", record["key_env"])
                )
            )
        ):
            raise ValueError("Invalid provider profile or disallowed model.")
        http_url(record.get("base_url"), "Profile endpoint")
    return data


def auth(profile):
    if profile is None:
        return {"api_key": os.getenv("H2_API_KEY")}
    env = profile.get("key_env")
    if env and not os.getenv(env):
        raise ValueError(f"Set {env} for this provider.")
    return {
        "api_key": os.getenv(env) if env else None,
        "provider": profile["provider"],
        "headers": {},
    }


async def diagnose(workspace, base_url, model, catalog, *, profile=None, online=False):
    lines = [
        f"Harness² {version('harness2-omnigent')}",
        f"Workspace  {workspace}",
        f"Checks  {len(catalog)} registered",
    ]
    for tool in ("git", "bash"):
        lines.append(f"{tool}  {shutil.which(tool) or 'missing'}")
    provider = profile["provider"] if profile else os.getenv("H2_PROVIDER", "chat")
    lines.append(f"Provider  {provider}  ·  Model  {model or 'unset'}")
    if not base_url:
        lines.append("Missing H2_BASE_URL. Set an inference API root.")
        return lines
    try:
        options = auth(profile)
        ChatModel(base_url=base_url, model=model or "test", **options)
        lines.append(
            f"Endpoint  {http_url(base_url, 'Endpoint').host}  ·  credentials {'configured' if options.get('api_key') else 'no API key'}"
        )
        if online:
            ids = await list_models(base_url, timeout=8, **options)
            lines.append(
                f"Model catalog reachable · {len(ids)} entries · selected model {'listed' if model in ids else 'not listed'}"
            )
    except (ProviderError, ValueError, OSError) as exc:
        lines.append(f"Provider check failed · {exc}")
    return lines
