"""Bounded local command execution shared by check catalogs and the shell tool."""

import asyncio
import os
import selectors
import signal
import subprocess
from pathlib import Path
from threading import Event
from time import monotonic


_SAFE_ENV = (
    "HOME",
    "TMPDIR",
    "LANG",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "UV_CACHE_DIR",
    "XDG_CACHE_HOME",
)


def _environment(extra: dict[str, str] | None = None) -> dict[str, str]:
    environment = {"PATH": os.getenv("PATH", os.defpath), "LC_ALL": "C"}
    for name in _SAFE_ENV:
        if value := os.getenv(name):
            environment[name] = value
    if extra:
        environment.update(extra)
    return environment


def execute(
    argv: list[str],
    directory: Path,
    timeout: float,
    cancelled: Event | None,
    *,
    capture: bool = True,
    limit: int = 8192,
    env: dict[str, str] | None = None,
) -> tuple[int | None, str]:
    """Drain output while running, retaining only its tail. Never inherit credentials."""
    deadline = monotonic() + timeout
    tail = bytearray()
    try:
        with (
            subprocess.Popen(
                argv,
                cwd=directory,
                stdin=subprocess.DEVNULL,
                shell=False,
                env=_environment(env),
                stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
                start_new_session=os.name == "posix",
            ) as child,
            selectors.DefaultSelector() as pipes,
        ):
            try:
                if child.stdout:
                    pipes.register(child.stdout, selectors.EVENT_READ)
                while pipes.get_map() or child.poll() is None:
                    remaining = deadline - monotonic()
                    if remaining <= 0 or (cancelled and cancelled.is_set()):
                        raise subprocess.TimeoutExpired(argv, timeout)
                    delay = min(0.1, remaining)
                    if not pipes.get_map():
                        try:
                            child.wait(timeout=delay)
                        except subprocess.TimeoutExpired:
                            continue
                    for key, _ in pipes.select(delay) if pipes.get_map() else []:
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            pipes.unregister(key.fileobj)
                        tail.extend(chunk)
                        del tail[:-limit]
            except BaseException:
                try:
                    if os.name == "posix":
                        os.killpg(child.pid, signal.SIGKILL)
                    else:
                        child.kill()
                except ProcessLookupError:
                    pass
                raise
            return child.returncode, tail.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return None, "Command stopped or timed out.\n" + tail.decode("utf-8", "replace")
    except (ValueError, OSError):
        return None, "Command could not be started."


async def cancellable(function, *args, **kwargs):
    """Signal the subprocess worker and wait for cleanup even on task cancellation."""
    cancelled = Event()
    task = asyncio.create_task(
        asyncio.to_thread(function, *args, cancelled=cancelled, **kwargs)
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancelled.set()
        await task
        raise
