"""Opt-in Bash processes for the lifetime of a standalone coding session."""

import asyncio
import codecs
import logging
import os
import secrets
import shlex
import signal
from dataclasses import dataclass, field
from pathlib import Path

SHELL_TOOLS = {
    "shell": (
        "Run an approved Bash command with a 90 second timeout.",
        {"command": "string"},
    ),
    "shell_start": (
        "Start an approved background Bash command and return its ID.",
        {"command": "string"},
    ),
    "shell_list": ("List active shell processes and recently completed commands.", {}),
    "shell_output": (
        "Read a shell process's recent combined output and current status.",
        {"id": "string"},
    ),
    "shell_stop": (
        "Request to terminate a shell process and its process group.",
        {"id": "string"},
    ),
    "shell_session_start": ("Start a persistent Bash shell in the checkout.", {}),
    "shell_session_run": (
        "Run an approved command in a persistent Bash shell, retaining its directory and variables.",
        {"id": "string", "command": "string"},
    ),
}

_APPROVALS = {
    "shell",
    "shell_start",
    "shell_stop",
    "shell_session_start",
    "shell_session_run",
}
_REMEMBERABLE = {"shell", "shell_start"}
_BASH = ["bash", "--noprofile", "--norc"]
_OUTPUT_LIMIT = 8192
_MAX_ACTIVE = 8
_MAX_RETAINED = 32
_TIMEOUT = 90
_LOG = logging.getLogger(__name__)


def validate_shell_call(name, arguments):
    if (
        name not in SHELL_TOOLS
        or not isinstance(arguments, dict)
        or arguments.keys() != SHELL_TOOLS[name][1].keys()
    ):
        raise ValueError("Invalid shell action arguments.")
    if "command" in arguments:
        command = arguments["command"]
        if (
            not isinstance(command, str)
            or not command.strip()
            or len(command) > 8192
            or "\0" in command
        ):
            raise ValueError("Expected a Bash command up to 8192 characters.")
        try:
            command.encode()
        except UnicodeError as error:
            raise ValueError("Expected a UTF-8 Bash command.") from error
    if "id" in arguments:
        process_id = arguments["id"]
        if (
            not isinstance(process_id, str)
            or not process_id.isascii()
            or not process_id.isdecimal()
        ):
            raise ValueError("Expected a shell process ID.")


@dataclass
class _Invocation:
    done: asyncio.Future
    marker: bytes
    output: str = ""
    pending: bytes = b""


@dataclass
class _Process:
    id: str
    kind: str
    command: str | None
    child: asyncio.subprocess.Process
    pipe: asyncio.ReadTransport
    task: asyncio.Task | None = None
    invocation: _Invocation | None = None
    output: str = ""
    stopping: asyncio.Lock = field(default_factory=asyncio.Lock)
    decoder: codecs.IncrementalDecoder = field(
        default_factory=lambda: codecs.getincrementaldecoder("utf-8")("replace")
    )

    @property
    def running(self):
        return self.task is not None and not self.task.done()

    def status(self):
        return {
            "id": self.id,
            "kind": self.kind,
            "command": self.command,
            "running": self.running,
            "exit_code": None if self.running else self.child.returncode,
        }


class ShellManager:
    """Own shell processes and keep bounded output tails for inspection."""

    approval_required = staticmethod(_APPROVALS.__contains__)
    rememberable = staticmethod(_REMEMBERABLE.__contains__)

    def __init__(self, workspace, on_event=None):
        self.workspace = Path(workspace).resolve(strict=True)
        self.on_event = on_event
        self._processes: dict[str, _Process] = {}
        self._next_id = 1
        self._closed = False
        self._starting = asyncio.Lock()

    @property
    def active(self):
        return any(process.running for process in self._processes.values())

    def _process(self, process_id):
        try:
            return self._processes[process_id]
        except KeyError:
            raise ValueError(f"Unknown shell process {process_id}.") from None

    def _emit(self, process, data, *, final=False):
        output = process.decoder.decode(data, final=final)
        if not output:
            return
        process.output = (process.output + output)[-_OUTPUT_LIMIT:]
        if (invocation := process.invocation) and not invocation.done.done():
            invocation.output = (invocation.output + output)[-_OUTPUT_LIMIT:]
        if self.on_event is not None:
            try:
                self.on_event(
                    {
                        "type": "shell_output",
                        "id": process.id,
                        "kind": process.kind,
                        "output": output,
                    }
                )
            except Exception:  # noqa: BLE001 - The listener cannot interrupt pipe drainage.
                _LOG.exception("Shell output listener failed")

    def _consume(self, process, data):
        invocation = process.invocation
        if invocation is None or invocation.done.done():
            self._emit(process, data)
            return
        data = invocation.pending + data
        invocation.pending = b""
        start = data.find(invocation.marker)
        if start == -1:
            # Only withhold the suffix if it may begin a split status marker.
            suffix = data.rfind(b"\x1e", max(0, len(data) - len(invocation.marker)))
            if suffix != -1 and invocation.marker.startswith(data[suffix:]):
                invocation.pending = data[suffix:]
                data = data[:suffix]
            self._emit(process, data)
            return
        self._emit(process, data[:start])
        end = start + len(invocation.marker)
        code, separator, remainder = data[end:].partition(b"\x1f")
        if not separator and len(code) <= 3:
            invocation.pending = data[start:]
        elif separator and code.isdigit() and len(code) <= 3:
            invocation.done.set_result(int(code))
            self._emit(process, remainder)
        else:
            self._emit(process, data[start:])

    @staticmethod
    def _signal(process, *, force=False):
        try:
            if os.name == "posix":
                os.killpg(
                    process.child.pid, signal.SIGKILL if force else signal.SIGTERM
                )
            elif force:
                process.child.kill()
            else:
                process.child.terminate()
        except ProcessLookupError:
            pass

    async def _watch(self, process):
        try:
            while data := await process.child.stdout.read(8192):
                self._consume(process, data)
            await process.child.wait()
        finally:
            # A descendant may still run after its parent and output pipes exit.
            self._signal(process, force=True)
            invocation = process.invocation
            pending = invocation.pending if invocation else b""
            self._emit(process, pending, final=True)
            if invocation and not invocation.done.done():
                invocation.done.set_result(None)

    async def _launch(self, argv, kind):
        loop = asyncio.get_running_loop()
        transport, protocol = await loop.subprocess_exec(
            lambda: asyncio.subprocess.SubprocessStreamProtocol(limit=65536, loop=loop),
            *argv,
            cwd=self.workspace,
            env={"PATH": os.getenv("PATH", os.defpath), "LC_ALL": "C"},
            stdin=asyncio.subprocess.PIPE
            if kind == "session"
            else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=os.name == "posix",
        )
        child = asyncio.subprocess.Process(transport, protocol, loop)
        return child, transport.get_pipe_transport(1)

    async def _spawn(self, kind, command=None):
        async with self._starting:
            if self._closed:
                raise ValueError("This shell manager is closed.")
            if (
                sum(process.running for process in self._processes.values())
                >= _MAX_ACTIVE
            ):
                raise ValueError("Stop a shell process before starting another.")
            if len(self._processes) >= _MAX_RETAINED:
                oldest = next(
                    key
                    for key, process in self._processes.items()
                    if not process.running
                )
                del self._processes[oldest]
            argv = [*_BASH, "-s"] if kind == "session" else [*_BASH, "-c", command]
            launch = asyncio.create_task(self._launch(argv, kind))
            try:
                child, pipe = await asyncio.shield(launch)
            except asyncio.CancelledError:
                try:
                    child, pipe = await launch
                except (OSError, ValueError):
                    pass
                else:
                    self._signal(_Process("", kind, command, child, pipe), force=True)
                    pipe.close()
                    await child.wait()
                raise
            except (OSError, ValueError) as error:
                raise ValueError("Could not start Bash.") from error
            process_id = str(self._next_id)
            self._next_id += 1
            process = _Process(process_id, kind, command, child, pipe)
            process.task = asyncio.create_task(self._watch(process))
            self._processes[process_id] = process
            if kind == "session":
                child.stdin.write(b"exec {__h2_status_fd}>&1\n")
            return process

    async def _stop(self, process):
        async with process.stopping:
            if process.running:
                self._signal(process)
                try:
                    await asyncio.wait_for(asyncio.shield(process.task), 1)
                except TimeoutError:
                    self._signal(process, force=True)
                    # Detached descendants may still hold a copy of the pipe.
                    process.pipe.close()
                    await asyncio.shield(process.task)
        return process.status()

    async def stop(self, process_id):
        stopping = asyncio.create_task(self._stop(self._process(process_id)))
        try:
            return await asyncio.shield(stopping)
        except asyncio.CancelledError:
            await stopping
            raise

    async def close(self):
        async with self._starting:
            self._closed = True
        await asyncio.gather(*(self.stop(pid) for pid in self._processes))

    async def _run(self, command):
        process = await self._spawn("command", command)
        try:
            await asyncio.wait_for(asyncio.shield(process.task), _TIMEOUT)
        except asyncio.CancelledError:
            await self.stop(process.id)
            raise
        except TimeoutError:
            await self.stop(process.id)
            return {
                "exit_code": None,
                "output": "Command timed out.\n" + process.output,
                "ok": False,
            }
        code = process.child.returncode
        return {"exit_code": code, "output": process.output, "ok": code == 0}

    async def _run_in_session(self, process_id, command):
        process = self._process(process_id)
        if (
            process.kind != "session"
            or not process.running
            or process.child.returncode is not None
        ):
            raise ValueError("Choose a running Bash session.")
        if process.invocation is not None:
            raise ValueError("This Bash session already has a command running.")
        token = secrets.token_hex(16)
        invocation = _Invocation(
            asyncio.get_running_loop().create_future(), b"\x1e" + token.encode() + b":"
        )
        process.invocation = invocation
        script = (
            f"builtin eval -- {shlex.quote(command)} </dev/null\n"
            f'builtin printf \'\\036{token}:%s\\037\' "$?" >&"$__h2_status_fd"\n'
        )
        try:
            process.child.stdin.write(script.encode())
            await process.child.stdin.drain()
            code = await asyncio.wait_for(asyncio.shield(invocation.done), _TIMEOUT)
        except asyncio.CancelledError:
            await self.stop(process_id)
            raise
        except TimeoutError:
            await self.stop(process_id)
            return {
                "id": process_id,
                "exit_code": None,
                "output": invocation.output,
                "ok": False,
                "error": "Command timed out and the session stopped.",
            }
        except (BrokenPipeError, ConnectionResetError):
            code = None
        finally:
            process.invocation = None
        result = {
            "id": process_id,
            "exit_code": code,
            "output": invocation.output,
            "ok": code == 0,
        }
        if code is None:
            result["error"] = "The Bash session closed during the command."
        return result

    async def call(self, name, arguments):
        validate_shell_call(name, arguments)
        if name == "shell":
            return await self._run(arguments["command"])
        if name == "shell_start":
            return (await self._spawn("background", arguments["command"])).status()
        if name == "shell_session_start":
            return (await self._spawn("session")).status()
        if name == "shell_list":
            return {
                "processes": [process.status() for process in self._processes.values()]
            }
        if name == "shell_output":
            process = self._process(arguments["id"])
            return {**process.status(), "output": process.output}
        if name == "shell_stop":
            return await self.stop(arguments["id"])
        return await self._run_in_session(arguments["id"], arguments["command"])
