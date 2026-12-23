"""Bounded, read-only Git commands for a workspace."""

import os
import subprocess
from pathlib import Path
from selectors import EVENT_READ, DefaultSelector
from time import monotonic

_MAX_OUTPUT = 32_000
_TIMEOUT = 5


class Git:
    def __init__(self, workspace: Path) -> None:
        self._workspace = workspace
        self._deadline = monotonic() + _TIMEOUT

    def run(
        self, *args: str, limit: int = _MAX_OUTPUT, optional: bool = False
    ) -> tuple[bytes, bool]:
        environment = {
            "PATH": os.environ.get("PATH", os.defpath),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_ALLOW_PROTOCOL": "",
        }
        try:
            with subprocess.Popen(
                [
                    "git",
                    "--no-pager",
                    "-c",
                    "core.fsmonitor=false",
                    "-c",
                    "diff.autoRefreshIndex=false",
                    "-c",
                    "status.submoduleSummary=false",
                    "-c",
                    "color.ui=false",
                    *args,
                ],
                cwd=self._workspace,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as process:
                try:
                    output, truncated = self._read(process, limit)
                    if not truncated:
                        remaining = max(0, self._deadline - monotonic())
                        if process.wait(timeout=remaining) != 0:
                            if optional:
                                return b"", False
                            raise ValueError(
                                "Git could not read the workspace repository"
                            )
                    return output, truncated
                finally:
                    if process.poll() is None:
                        process.kill()
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(
                "Git is unavailable or exceeded the workspace command time limit"
            ) from exc

    def _read(self, process: subprocess.Popen, limit: int) -> tuple[bytes, bool]:
        assert process.stdout is not None
        output = bytearray()
        with DefaultSelector() as selector:
            selector.register(process.stdout, EVENT_READ)
            while len(output) <= limit:
                remaining = self._deadline - monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise subprocess.TimeoutExpired("git", _TIMEOUT)
                data = os.read(
                    process.stdout.fileno(), min(8192, limit - len(output) + 1)
                )
                if not data:
                    return bytes(output), False
                output.extend(data)
        return bytes(output[:limit]), True
