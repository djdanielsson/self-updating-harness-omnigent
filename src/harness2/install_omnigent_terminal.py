"""Opt-in terminal and session model picker for Omnigent 0.27.0 Linux images."""

import argparse
import os
import sys
import tempfile
from importlib.metadata import distribution
from pathlib import Path

_ANCHOR = "        resource_role=OMNIGENT_REPL_TERMINAL_ROLE,\n"
_IMPORT = "    from harness2.omnigent_terminal import prepare_pane\n"


def patched(source: str, binary: Path) -> str:
    start = source.index("async def _auto_create_repl_terminal(")
    end = source.index("\nasync def ", start + 1)
    section = source[start:end]
    hook = f"        prepare_terminal=prepare_pane(agent_spec, session_id, server_client, {str(binary)!r}),\n"
    launch = "    terminal_view = await resource_registry.launch_auxiliary_terminal(\n"
    if section.count(launch) != 1 or section.count(_ANCHOR) != 1:
        raise ValueError("Unrecognized Omnigent REPL launch")
    if _IMPORT + launch in section and _ANCHOR + hook in section:
        return source
    if "prepare_terminal=" in section or _IMPORT in section:
        raise ValueError("Conflicting terminal hook in Omnigent")
    section = section.replace(launch, _IMPORT + launch).replace(_ANCHOR, _ANCHOR + hook)
    return source[:start] + section + source[end:]


def _replace(source, before, after):
    if source.count(after) == 1:
        return source
    if source.count(before) != 1:
        raise ValueError("Unrecognized Omnigent model picker code")
    return source.replace(before, after)


def runner_models(source):
    before = '        harness = _session_harness_name(session_id)\n        if harness == "claude-native":'
    return _replace(
        source,
        before,
        """        harness = _session_harness_name(session_id)
        if harness == "harness2":
            from harness2.omnigent_models import model_rows
            return JSONResponse(content={"models": model_rows()})
        if harness == "claude-native":""",
    )


def server_models(source):
    # Use Omnigent's existing asynchronous fetch, cache and model-options SSE
    # notification. Community SDK sessions don't have a legacy native alias.
    start = source.index("async def _fetch_model_options(")
    prefix, tail = source[:start], source[start:]
    tail = _replace(
        tail,
        "    if endpoint is None:\n        # ACP sessions",
        '    if endpoint is None and harness != "harness2":\n        # ACP sessions',
    )
    tail = _replace(
        tail,
        'fallback_path=f"/v1/sessions/{session_id}/{endpoint}",',
        'fallback_path=f"/v1/sessions/{session_id}/{endpoint}" if endpoint else None,',
    )
    # Signal the configured picker on the *response* only. Leave the stored
    # inference snapshot and any managed provider's restrictions untouched.
    tail = _replace(
        tail,
        "    response.inference_configured = inference_configured\n",
        """    response.inference_configured = inference_configured
    if harness == "harness2" and not inference_configured and model_options:
        response.inference_configured = True
        if not response.llm_model:
            response.llm_model = conv.model_override or next(
                (row["id"] for row in model_options if row.get("isDefault")), None
            )
""",
    )
    return prefix + tail


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("/usr/local/bin/h2-native"))
    parser.add_argument(
        "--server",
        action="store_true",
        help="Install the web picker on the server instead of the runner",
    )
    parser.add_argument(
        "--install", action="store_true", help="Update the installed Omnigent package"
    )
    args = parser.parse_args()
    dist = distribution("omnigent")
    if sys.platform != "linux" or dist.version != "0.27.0":
        parser.error("This integration targets Omnigent 0.27.0 on Linux")
    if args.server:
        hooks = {"server/routes/_sessions/orchestration.py": server_models}
    else:
        binary = args.binary.resolve(strict=True)
        if not binary.is_file() or not os.access(binary, os.X_OK):
            parser.error("Expected an executable h2-native binary")
        hooks = {
            "runner/native/orchestration.py": lambda source: patched(source, binary),
            "runner/model_option_routes.py": runner_models,
        }
    changes = {}
    for name, patch in hooks.items():
        path = Path(dist.locate_file("omnigent/" + name))
        source = path.read_text()
        result = patch(source)
        compile(result, str(path), "exec")
        if source != result:
            changes[path] = result
    if not args.install and changes:
        print("Compatible image. Use --install to enable the integration.")
        return
    for path, result in changes.items():
        # Replace the file without modifying any hard-linked package cache.
        with tempfile.TemporaryDirectory(dir=path.parent) as root:
            updated = Path(root) / path.name
            updated.write_text(result)
            updated.chmod(path.stat().st_mode & 0o777)
            updated.replace(path)
    print(
        "Harness² server picker installed"
        if args.server
        else "Harness² terminal and runner catalog installed"
    )


if __name__ == "__main__":
    main()
