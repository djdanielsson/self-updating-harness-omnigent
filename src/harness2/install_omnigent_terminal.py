"""Opt-in image build step for Omnigent 0.27.0 Linux hosts."""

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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("/usr/local/bin/h2-native"))
    parser.add_argument(
        "--install", action="store_true", help="Update the host image's runner"
    )
    args = parser.parse_args()
    dist = distribution("omnigent")
    if sys.platform != "linux" or dist.version != "0.27.0":
        parser.error("This hook targets Omnigent 0.27.0 on Linux")
    binary = args.binary.resolve(strict=True)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        parser.error("Expected an executable h2-native binary")
    path = Path(dist.locate_file("omnigent/runner/native/orchestration.py"))
    source = path.read_text()
    result = patched(source, binary)
    compile(result, str(path), "exec")
    if source == result:
        print("Harness² terminal hook installed")
    elif args.install:
        # Replace the file without modifying any hard-linked package cache.
        with tempfile.TemporaryDirectory(dir=path.parent) as root:
            updated = Path(root) / path.name
            updated.write_text(result)
            updated.chmod(path.stat().st_mode & 0o777)
            updated.replace(path)
        print("Installed Harness² terminal hook")
    else:
        print(
            "Compatible host. Use --install during the host image build to enable Terminal."
        )


if __name__ == "__main__":
    main()
