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

from .config import response_limit
from .omnigent_commands import AGENT_COMMANDS
from .omnigent_models import model_rows, select_model

_LOG = logging.getLogger(__name__)
_TASKS = set()
_LIMIT = 128 * 1024
_HELP = {
    "/model": "[ID | number | default]   List or switch the shared model",
    "/models": "List configured models",
    "/session": "Show the session and current model",
    "/status": "Show the session, model, context and response limit",
    "/context": "Show last token usage and context capacity",
    "/shell": "COMMAND   Run a one-shot workspace command (also !COMMAND)",
    "/changes": "Show Git status",
    "/pwd": "Show the workspace directory",
    **AGENT_COMMANDS,
    "/interrupt": "Interrupt the agent (Esc)",
    "/clear": "Clear this screen only",
    "/refresh": "Reload recent Chat messages",
    "/help": "List commands",
    "/quit": "Close this pane (Ctrl+C)",
}


async def _session_info(client, base):
    response = await client.get(base, params={"include_usage": "false"}, timeout=10)
    response.raise_for_status()
    return response.json()


def _current_model(info):
    return (
        info.get("model_override")
        or info.get("llm_model")
        or os.environ.get("H2_MODEL")
        or "unknown"
    )


async def _show_status(writer, session_id, info):
    model = _current_model(info)
    total, window = info.get("last_total_tokens"), info.get("context_window")
    if isinstance(window, int) and window > 0 and isinstance(total, int) and total >= 0:
        bars = min(10, round(total * 10 / window))
        model += (
            "  " + "▰" * bars + "▱" * (10 - bars) + f"  {total / window:.0%} context"
        )
    await _send(
        writer,
        "status",
        title="Harness² · Omnigent",
        version_name=session_id,
        mode="Shared with Chat",
        hosted_footer=model + "  ·  Esc interrupt  ·  Approvals in Chat",
    )


async def _local_command(client, base, session_id, writer, name, value):
    if name == "/help":
        return "\n".join(f"{cmd}  {usage}" for cmd, usage in _HELP.items())
    if name in {"/new", "/resume", "/sessions", "/clean"}:
        return (
            "This pane is bound to "
            + session_id
            + ". Use New Chat or the session list to change sessions."
        )
    if name in {"/shell", "/changes", "/pwd"}:
        command = {"/changes": "git status --short --branch", "/pwd": "pwd"}.get(
            name, value
        )
        if not command:
            return "Usage  /shell COMMAND or !COMMAND"
        await _send(writer, "line", style="user", text="$ " + command)
        # Only interactive pane input reaches the server's owner-only workspace
        # route. Never interpret Chat history or agent output as shell input.
        response = await client.post(
            base + "/resources/environments/default/shell",
            json={"command": command, "timeout": 30},
            timeout=40,
        )
        response.raise_for_status()
        result = response.json()
        output = "\n".join(
            str(result[k]).rstrip() for k in ("stdout", "stderr") if result.get(k)
        )
        if len(output) > 15500:
            output = output[:15500] + "\n[output truncated]"
        status = (
            "Timed out" if result.get("timed_out") else f"Exit {result['exit_code']}"
        )
        return f"{output}\n{status}" if output else status
    if name in {"/model", "/models"}:
        if value and name == "/model":
            selected = select_model(value)
            response = await client.patch(
                base, json={"model_override": selected}, timeout=15
            )
            response.raise_for_status()
            await _show_status(writer, session_id, {"model_override": selected})
            return f"Selected {selected} for the next turn in Chat and Terminal."
        info = await _session_info(client, base)
        await _show_status(writer, session_id, info)
        lines = [f"Current model  {_current_model(info)}"]
        rows = model_rows()
        for n, row in enumerate(rows, 1):
            lines.append(
                f"{n}. {row['id']}" + (" (default)" if row["isDefault"] else "")
            )
        if name == "/model" and len(rows) > 1:
            await _send(
                writer,
                "models",
                current=_current_model(info),
                items=[
                    {"id": row["id"], "title": "default" if row["isDefault"] else ""}
                    for row in rows
                ],
            )
        if len(rows) < 2:
            lines.append("Set H2_ALLOWED_MODELS on the runner to offer more models.")
        lines.append("Use /model ID or /model NUMBER to switch.")
        return "\n".join(lines)
    if name in {"/session", "/status", "/context"}:
        info = await _session_info(client, base)
        await _show_status(writer, session_id, info)
        total = info.get("last_total_tokens")
        window = info.get("context_window")
        label = (
            f"{total:,} tokens" if isinstance(total, int) else "No token usage reported"
        )
        if isinstance(window, int) and window > 0 and isinstance(total, int):
            label = f"{total:,} / {window:,} tokens ({total / window:.0%})"
        limit = response_limit()
        budget = (
            "Unlimited" if limit is None else f"{limit} model responses per request"
        )
        return (
            f"Session  {session_id}\nModel  {_current_model(info)}\nContext  {label}\n"
            f"Response limit  {budget}"
        )
    return f"Unknown hosted command {name}. Use /help to list commands."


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
    await _send(writer, "hello", version=1, commands=list(_HELP))
    await _show_status(writer, session_id, {})
    initial = True
    cursor = None
    failed = False
    interval = 1
    while True:
        try:
            previous = cursor
            cursor = await _history(client, base, writer, cursor)
            if initial or previous != cursor:
                initial = False
                # Session metadata is optional. A failed read must not block sending.
                with contextlib.suppress(httpx.HTTPError, ValueError):
                    await _show_status(
                        writer, session_id, await _session_info(client, base)
                    )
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
            if not text:
                continue
            if text in {"/refresh", "/clear"}:
                if text == "/refresh":
                    cursor = None
                await _send(writer, "reset")
                continue
            if text.startswith("!"):
                text = "/shell " + text[1:].lstrip()
            name, *args = text.split(maxsplit=1)
            if name == "/interrupt":
                action = "cancel"
                body = {"type": "interrupt"}
            elif name.startswith("/") and name not in AGENT_COMMANDS:
                try:
                    reply = await _local_command(
                        client, base, session_id, writer, name, args[0] if args else ""
                    )
                except httpx.HTTPError as error:
                    status = getattr(
                        getattr(error, "response", None), "status_code", None
                    )
                    reply = f"{name} failed ({status or 'network error'}). No automatic retry."
                except (KeyError, TypeError, json.JSONDecodeError):
                    reply = f"Unexpected Omnigent response to {name}."
                except ValueError as error:
                    reply = str(error)
                await _send(writer, "line", style="note", text=reply)
                continue
            else:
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
