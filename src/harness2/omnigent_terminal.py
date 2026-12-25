"""Serve one managed Ratatui pane using Omnigent's authenticated runner client."""

import asyncio
import contextlib
import json
import logging
import os
import socket
import struct
from pathlib import Path
from urllib.parse import quote

import httpx

_LOG = logging.getLogger(__name__)
_TASKS = set()
_LIMIT = 128 * 1024
_HELP = (
    "Enter sends a message to this Omnigent conversation. Esc interrupts the turn. "
    "Use Chat for approvals, attachments and tool details. "
    "Use Omnigent to switch or create sessions. Ctrl+C closes only this pane."
)


def prepare_pane(agent_spec, session_id, server_client, binary):
    """Called by the opt-in Linux host image hook, on launch and recreation."""
    spec = getattr(agent_spec, "spec", agent_spec)
    if getattr(getattr(spec, "executor", None), "harness_kind", None) != "harness2":
        return None
    sandbox = getattr(getattr(spec, "os_env", None), "sandbox", None)
    if getattr(sandbox, "type", None) != "none":
        return None  # The socket transport requires a shared process namespace.

    async def prepare(instance):
        if instance.sandbox_policy is not None:
            raise RuntimeError(
                "Unexpected sandbox policy for the hosted Harness² terminal"
            )
        path = instance.private_dir / "h2.sock"
        instance.command = binary
        instance.args = ["omnigent", str(path)]
        instance.inherit_env = False
        instance.env = {
            key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ
        }
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.setblocking(False)
            listener.bind(str(path))
            path.chmod(0o600)
            listener.listen(1)
            task = asyncio.create_task(
                _accept(listener, instance, session_id, server_client),
                name=f"h2-terminal-{session_id}",
            )
        except BaseException:
            listener.close()
            raise
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)

    return prepare


async def _accept(listener, instance, session_id, client):
    # The private directory is removed on launch failure, close or runner teardown.
    try:
        with listener:
            loop = asyncio.get_running_loop()
            while instance.private_dir.is_dir():
                try:
                    peer, _ = await asyncio.wait_for(loop.sock_accept(listener), 3)
                except TimeoutError:
                    continue
                try:
                    credentials = peer.getsockopt(
                        socket.SOL_SOCKET, socket.SO_PEERCRED, 12
                    )
                    pid, uid, _ = struct.unpack("iII", credentials)
                    if uid != os.geteuid() or pid != await asyncio.to_thread(
                        instance.pane_pid_sync
                    ):
                        continue
                    if not Path(f"/proc/{pid}/exe").samefile(instance.command):
                        continue
                    reader, writer = await asyncio.open_unix_connection(
                        sock=peer, limit=_LIMIT
                    )
                    peer = None  # StreamWriter owns the socket.
                    break
                finally:
                    if peer is not None:
                        peer.close()
            else:
                return
        try:
            await _session(reader, writer, client, session_id, instance)
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        _LOG.error(
            "Harness² terminal stopped for %s (%s)", session_id, type(error).__name__
        )


async def _send(writer, event, **fields):
    writer.write(json.dumps({"event": event, **fields}).encode() + b"\n")
    await writer.drain()


async def _history(client, base, writer, cursor):
    params = {"type": "message", "limit": 40, "order": "desc" if not cursor else "asc"}
    if cursor:
        params["after"] = cursor
    response = await client.get(base + "/items", params=params, timeout=10)
    response.raise_for_status()
    items = response.json()["data"]
    for item in items if cursor else reversed(items):
        cursor = item["id"]
        if item.get("role") not in ("user", "assistant"):
            continue
        text = "\n".join(
            part["text"]
            for part in item.get("content", [])
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
        if text:
            await _send(writer, "line", style=item["role"], text=text[:16000])
    return cursor


async def _session(reader, writer, client, session_id, instance):
    # Never accept a session id, endpoint, credential or raw event from the pane.
    base = "/v1/sessions/" + quote(session_id, safe="")
    if json.loads(await asyncio.wait_for(reader.readline(), 5)) != {"version": 1}:
        return
    await _send(writer, "hello", version=1, commands=["/help", "/refresh", "/quit"])
    await _send(
        writer,
        "status",
        title="Harness² · Omnigent",
        version_name=session_id,
        mode="Shared with Chat",
        hosted_footer="Esc interrupt · Approvals and tools in Chat",
    )
    cursor = None
    failed = False
    interval = 1
    while True:
        try:
            previous = cursor
            cursor = await _history(client, base, writer, cursor)
            interval = 1 if previous != cursor else min(interval + 1, 5)
            if failed:
                await _send(writer, "line", style="note", text="Reconnected to Chat.")
            failed = False
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            status = getattr(getattr(error, "response", None), "status_code", None)
            if status in (400, 404) and cursor:
                cursor = None
                await _send(writer, "reset")
            if not failed:
                await _send(
                    writer,
                    "line",
                    style="warning",
                    text=f"Chat unavailable ({status or 'connection error'}). Retrying…",
                )
            failed = True
            interval = 5
        # A detached tmux pane can live for days. Do not poll the session
        # API in the background while the user is away.
        while True:
            try:
                line = await asyncio.wait_for(reader.readline(), interval)
                break
            except TimeoutError:
                attached = await instance._tmux_output(
                    "display-message",
                    "-p",
                    "-t",
                    instance.tmux_target,
                    "#{session_attached}",
                )
                if attached.strip() != "0":
                    line = None
                    break
                interval = 5
        if line is None:
            continue
        if not line:
            return
        request = json.loads(line)
        action = request.get("action")
        if action == "quit":
            return
        if action == "cancel":
            body = {"type": "interrupt"}
        elif action == "prompt" and isinstance(request.get("text"), str):
            text = request["text"].strip()
            if text == "/refresh":
                cursor = None
                await _send(writer, "reset")
                continue
            if not text or text.startswith("/"):
                await _send(writer, "line", style="note", text=_HELP)
                continue
            body = {
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            }
        else:
            continue
        try:
            response = await client.post(base + "/events", json=body, timeout=30)
            response.raise_for_status()
            interval = 1
            await _send(
                writer,
                "line",
                style="note",
                text="Interrupt requested." if action == "cancel" else "Sent to Chat.",
            )
        except httpx.HTTPError as error:
            status = getattr(getattr(error, "response", None), "status_code", None)
            await _send(
                writer,
                "line",
                style="warning",
                text=f"Delivery unconfirmed ({status or 'network'}). Check Chat before retrying.",
            )
