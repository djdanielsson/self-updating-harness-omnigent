"""Session and operator services for the Rust terminal client."""

import argparse
import asyncio
import json
import logging
import os
import sys

from sqlalchemy.exc import SQLAlchemyError

from . import worker_commands
from .cli import draft_diff, make_parser
from .coding import CodingTools, attach
from .conversation import Conversation, configured_context_window, conversation_bytes
from .demo import demonstrate
from .management import manage
from .models import is_model_allowed, thinking_levels
from .native import FRAME_LIMIT, PROTOCOL_VERSION, read_frame
from .provider import ChatModel, ProviderError
from .routes import Fallback, auth, profiles
from .standalone import (
    bind_session,
    default_database,
    describe_event,
    model_selection,
    workspace_settings,
)
from .store import Store
from .terminal_commands import COMMANDS, run_command
from .timeline import clear_session, fork_session
from .worker_pool import label as worker_label
from .worktrees import session_workspace

# The command implementations for these controls operate on session services.
SHARED = set(COMMANDS) - {"/rewind"}
LOCAL = {
    "/help",
    "/session",
    "/sessions",
    "/new",
    "/clean",
    "/resume",
    "/compact",
    "/compress",
    "/summary",
    "/context",
    "/changes",
    "/undo",
    "/tools",
    "/save",
    "/promote",
    "/versions",
    "/diff",
    "/harness",
    "/demo",
    "/recover",
    "/retry",
    "/clear",
    "/model",
    "/image",
    "/rename",
    "/older",
    "/rewind",
}


def send(event, **data):
    frame = json.dumps({"event": event, **data}, ensure_ascii=True, allow_nan=False)
    if len(frame) + 1 > FRAME_LIMIT:
        raise ValueError("Terminal event exceeds the protocol size limit.")
    sys.stdout.write(frame + "\n")
    sys.stdout.flush()


class NativeSession:
    def __init__(self, args, store):
        self.args = args
        self.root_workspace, self.catalog, self.project = workspace_settings(args)
        self.store = store
        self.initial_url = args.base_url
        self.profiles = profiles(args.profiles, self.root_workspace)
        self.profile = None
        self.route_name = "default"
        self.backup = None
        self.bash_id = None
        self.approval = None
        self.corrections = []
        self.attachment = attach(args.image) if args.image else None
        self.window = None
        self.start_session(args)

    @property
    def provider(self):
        return (
            self.profile["provider"]
            if self.profile
            else os.getenv("H2_PROVIDER", "chat")
        )

    def start_session(self, options, grant=None, source=None):
        grant = grant or bind_session(
            options, self.store, self.project, sorted(self.catalog)
        )
        workspace = session_workspace(
            self.store,
            grant["session_id"],
            self.root_workspace,
            enabled=options.worktree and not options.resume,
            start_from=source,
        )
        tools = CodingTools(
            options, self.store, grant, workspace, self.catalog, self.approve
        )
        self.args, self.tools, self.workspace = options, tools, workspace
        self.snapshot = grant
        self.head = self.store.head(self.project)
        self.conversation = Conversation(self.store, grant)
        self.model_id, self.reasoning_effort = model_selection(
            options, self.store, grant
        )
        self.window = None
        self.bash_id = None
        self.earliest = (
            self.conversation.turns[0]["seq"] if self.conversation.turns else 1
        )
        self.sync_model()
        tools.workers.notify = lambda job: send(
            "worker", id=job["id"], status=job["status"], text=worker_label(job)
        )
        tools.shell.on_event = lambda e: send("shell", id=e["id"], text=e["output"])

    def sync_model(self):
        self.tools.model_id = self.model_id
        self.tools.reasoning_effort = self.reasoning_effort
        self.tools.model_factory = self.make_model
        self.tools.workers.factory = lambda model, effort: self._make_model(
            model, effort
        )
        self.tools.workers.provider = self.provider

    def _make_model(self, model, effort, *, stream=False):
        if not self.args.base_url or not model:
            raise ValueError("Set H2_BASE_URL and H2_MODEL, or use /demo.")
        return ChatModel(
            base_url=self.args.base_url,
            model=model,
            reasoning_effort=effort,
            **auth(self.profile),
            on_delta=self.delta if stream and not self.args.no_stream else None,
        )

    def make_model(self, *, stream=False):
        primary = self._make_model(self.model_id, self.reasoning_effort, stream=stream)
        if not self.backup:
            return primary
        backup = self._make_model(self.backup, None, stream=stream)
        return Fallback(
            primary, backup, lambda: self.line(f"Using fallback {self.backup}.")
        )

    def switch_provider(self, name):
        if name != "default" and name not in self.profiles:
            raise ValueError("Use /provider to list configured profiles.")
        profile = self.profiles.get(name)
        auth(profile)
        self.profile, self.route_name = profile, name
        self.args.base_url = profile["base_url"] if profile else self.initial_url
        self.model_id = (
            profile["model"] if profile else self.args.model or os.getenv("H2_MODEL")
        )
        self.reasoning_effort = None
        self.backup = None
        self.window = None
        self.tools.journal.reset_context()
        self.sync_model()

    async def delta(self, text):
        send("delta", text=text)

    def line(self, text, style="note"):
        send("line", text=str(text), style=style)

    def show_diff(self, text):
        self.line(text, "diff")

    def restore(self):
        chat = self.conversation
        send("reset")
        if self.earliest > 1:
            self.line(f"{self.earliest - 1} earlier turns. Use /older to load them.")
        for turn in chat.turns:
            self.line(turn["prompt"], "user")
            self.line(turn["answer"], "assistant")
        if self.tools.journal.interrupted:
            self.line("Unfinished task. Use /tools or /recover.", "warning")
        self.status()

    def status(self):
        data = self.tools.journal.data
        tokens = (
            data.get("context_tokens")
            if data.get("model") in {None, self.model_id}
            else None
        )
        history = self.tools.journal.context(
            self.conversation.turns, self.conversation.through
        )
        size = conversation_bytes(history, self.conversation.summary)
        send(
            "status",
            title=f"Harness²   {self.project}   ·   {self.conversation.session_id}",
            model=self.model_id or "No model configured",
            mode="planning"
            if self.tools.plan.enabled
            else "write"
            if self.args.write
            else "read only",
            version_name=self.snapshot["version"],
            todo=self.tools.plan.progress(),
            tokens=tokens if type(tokens) is int and tokens >= 0 else None,
            payload_bytes=size,
            window=self.window or configured_context_window(),
        )

    async def approve(self, name, args):
        if self.approval is not None:
            raise ValueError("Another approval is already pending.")
        options = dict(args)
        if name == "merge_worker":
            self.show_diff(options.pop("diff"))
        self.approval = asyncio.get_running_loop().create_future()
        try:
            send(
                "approval",
                text=f"Allow {name}?\n{json.dumps(options, ensure_ascii=True)}",
            )
            return await self.approval
        finally:
            self.approval = None
            send("approval_closed")

    def steer(self):
        if not self.corrections:
            return None
        message = "\n".join(self.corrections)
        self.corrections.clear()
        return message

    async def report(self, event):
        kind = event["type"]
        if kind == "request":
            send("activity", text=f"Thinking · response {event['turn']}")
            self.tools.journal.reset_context()
            self.status()
        elif kind == "usage":
            self.status()
        elif kind in {"tool", "policy"}:
            send("activity", text=event.get("name", "Updated harness"))
        elif kind == "tool_result":
            self.line(
                event.get("summary", event["name"]),
                "tool" if event["ok"] else "warning",
            )
            if event["name"] in {"todo", "update_plan"}:
                self.status()
        elif kind == "planning":
            self.line(event["text"], "note")
        elif text := describe_event(event):
            self.line(text, "note")

    async def run_prompt(self, prompt, *, recover=False):
        model = self.make_model(stream=True)
        self.window = getattr(model, "context_window", None)
        if self.args.auto_compact and self.conversation.needs_compaction(
            self.snapshot["spec"], self.tools.journal, model
        ):
            await self.compact("")
        if recover:
            prompt = self.tools.journal.data.get("prompt", "")
        self.line(prompt, "user")
        image, self.attachment = self.attachment, None
        result = await self.tools.run(
            model,
            self.conversation,
            prompt,
            self.report,
            steering=self.steer,
            recover=recover,
            image=image,
        )
        self.line(
            result["text"],
            "assistant" if result["status"] == "completed" else "warning",
        )

    async def compact(self, focus):
        await self.conversation.compact(self.make_model(), focus)
        self.tools.journal.reset_context()
        self.line(f"Summarized through turn {self.conversation.through}.")

    async def close(self):
        self.tools.workers.notify = None
        self.tools.shell.on_event = None
        await self.tools.workers.close()
        await self.tools.shell.close()

    async def switch(self, options, grant=None, source=None):
        old = self.tools
        self.start_session(options, grant, source)
        old.workers.notify = None
        old.shell.on_event = None
        await old.workers.close()
        await old.shell.close()
        self.restore()

    async def branch(self, name, *, frozen=False, through=None, options=None):
        if self.tools.gate.pending:
            raise ValueError("Resolve pending checks before forking.")
        grant = fork_session(
            self.store, self.tools.journal, name, frozen=frozen, through=through
        )
        options = options or argparse.Namespace(**vars(self.args))
        options.resume = None
        options.worktree = options.worktree or self.workspace != self.root_workspace
        await self.switch(options, grant, self.workspace)

    def list_sessions(self):
        rows = self.tools.plan.include_todo_sessions(
            self.project, self.tools.workers.picker(self.project)
        )
        send(
            "sessions",
            items=[
                {"id": row["session_id"], "title": row.get("title") or ""}
                for row in rows
            ],
        )

    async def switch_command(self, name, value):
        options = argparse.Namespace(**vars(self.args))
        options.session = options.resume = options.version = None
        options.clean = name == "/clean"
        if name == "/resume":
            if not value:
                self.list_sessions()
                return
            options.resume, options.frozen, options.learning_budget = value, False, None
        elif name == "/new":
            if value == "--worktree" or value.startswith("--worktree "):
                options.worktree = True
                value = value.removeprefix("--worktree").strip()
            if value.startswith("--session "):
                options.session = value.removeprefix("--session ").strip()
            else:
                options.version = value or None
        elif value:
            raise ValueError("Use /clean without a version.")
        await self.switch(options)

    async def command(self, name, value):
        if name in SHARED:
            return await run_command(self, name, value)
        match name:
            case "/help":
                self.line(
                    "  ".join(sorted(LOCAL | SHARED))
                    + "\nEnter send · Esc interrupt · Ctrl+C exit"
                )
            case "/new" | "/clean" | "/resume":
                await self.switch_command(name, value)
            case "/sessions":
                self.list_sessions()
            case "/compact" | "/compress":
                await self.compact(value)
            case "/summary":
                self.line(self.conversation.summary or "No summary yet.")
            case "/context":
                self.status()
                self.line(
                    f"{self.conversation.count} turns · {self.conversation.through} summarized. The footer shows current context usage."
                )
            case "/changes":
                self.show_diff(await self.tools.files.changes())
            case "/undo":
                self.line(await self.tools.files.undo())
            case "/tools":
                tools = self.tools.journal.data.get("tools", [])
                for tool in tools:
                    self.line(
                        f"{tool['call']['function']['name']}\n{tool['result'] or 'Outcome unknown'}",
                        "tool",
                    )
                if not tools:
                    self.line("No tool calls yet.")
            case "/session":
                self.line(
                    json.dumps(
                        {
                            k: self.snapshot[k]
                            for k in ("session_id", "mode", "version", "spec")
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            case "/diff":
                self.show_diff(
                    draft_diff(self.snapshot) or "No changes to this harness."
                )
            case "/save":
                self.store.save(
                    self.conversation.session_id, value, self.snapshot["digest"]
                )
                self.line(f"Saved {value}.")
            case "/promote":
                self.head = self.store.promote(
                    self.project, value, self.head["generation"]
                )
                self.line(f"New sessions now start at {value}.")
            case "/versions":
                self.line(
                    "\n".join(
                        [
                            f"Default {self.head['name']}",
                            *[v["name"] for v in self.store.versions(self.project)],
                        ]
                    )
                )
            case "/harness":
                await manage(self, value)
            case "/demo":
                await demonstrate(self.line)
            case "/recover":
                if not self.tools.journal.interrupted:
                    raise ValueError("No interrupted task to recover.")
                await self.run_prompt("", recover=True)
            case "/retry":
                prompt = self.tools.journal.data.get("prompt")
                if not prompt:
                    raise ValueError("No task to retry.")
                await self.run_prompt(prompt)
            case "/clear":
                if self.tools.shell.active or self.tools.workers.running:
                    raise ValueError("Stop running jobs before clearing.")
                await clear_session(self.store, self.tools.journal, self.tools.files)
                self.tools.plan.save([], enabled=False)
                self.tools.workers.clear()
                self.conversation.reload()
                self.restore()
            case "/model":
                model, _, effort = value.partition(" ")
                if not model:
                    self.line(
                        self.model_id or "Set H2_MODEL or use /model ID [EFFORT]."
                    )
                    return
                if not is_model_allowed(model, self.model_id) or (
                    effort and effort not in thinking_levels(model, self.provider)
                ):
                    raise ValueError(
                        "Choose an allowed model and supported thinking level."
                    )
                self.store.set_model_settings(
                    self.conversation.session_id, model, effort or None
                )
                self.model_id, self.reasoning_effort = model, effort or None
                self.window = None
                self.tools.journal.reset_context()
                self.sync_model()
            case "/image":
                self.attachment = attach(value) if value else None
                self.line(
                    "Image attached." if self.attachment else "Attachment cleared."
                )
            case "/rename":
                self.store.rename_chat(
                    self.conversation.session_id, self.conversation.generation, value
                )
            case "/older":
                page = self.store.chat(
                    self.conversation.session_id, before=self.earliest, limit=30
                )
                if not page["turns"]:
                    self.line("No earlier turns.")
                else:
                    self.earliest = page["turns"][0]["seq"]
                    send("prepend", turns=page["turns"])
            case "/rewind":
                await self.rewind(value)
            case _:
                raise ValueError("Unknown command. Use /help.")

    async def rewind(self, value):
        from .timeline import rewind_session

        if not value.isdecimal() or int(value) > self.conversation.count:
            raise ValueError("Choose a completed turn from /timeline, or 0.")
        if self.tools.shell.active or self.tools.workers.running:
            raise ValueError("Stop running jobs before rewinding.")
        turn = int(value)
        if not await self.approve("rewind", {"through": turn}):
            return
        await rewind_session(
            self.store,
            self.tools.journal,
            self.tools.files,
            turn,
            expected_count=self.conversation.count,
        )
        self.conversation.reload()
        self.restore()

    async def act(self, text):
        send("busy", active=True)
        try:
            if text.startswith("/"):
                name, _, value = text.partition(" ")
                await self.command(name, value.strip())
            else:
                await self.run_prompt(text)
        except asyncio.CancelledError:
            self.line(
                "Cancelled. Use /recover to continue an unfinished task.", "warning"
            )
            raise
        except (ValueError, ProviderError) as exc:
            self.line(str(exc), "warning")
        except (SQLAlchemyError, OSError, TypeError):
            self.line("The session could not complete the operation.", "warning")
        finally:
            self.corrections.clear()
            self.snapshot = await self.tools.snapshot()
            self.status()
            send("busy", active=False)


async def serve(args, store):
    reader = asyncio.StreamReader(limit=FRAME_LIMIT)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader),
        sys.stdin.buffer,
    )
    hello = await read_frame(reader)
    if not hello or hello.get("version") != PROTOCOL_VERSION:
        raise ValueError("Incompatible terminal protocol.")
    session = NativeSession(args, store)
    send(
        "hello",
        version=PROTOCOL_VERSION,
        commands=sorted(LOCAL | SHARED | {"/quit", "/steer"}),
    )
    session.restore()
    task = None
    try:
        while frame := await read_frame(reader):
            action = frame.get("action")
            if action == "quit":
                break
            if action == "cancel" and task and not task.done():
                task.cancel()
            elif (
                action == "approval"
                and session.approval
                and not session.approval.done()
            ):
                session.approval.set_result(frame.get("allow") is True)
            elif (
                action == "prompt"
                and isinstance(text := frame.get("text"), str)
                and text.strip()
            ):
                if task and not task.done():
                    if (
                        text.startswith("/steer ")
                        and len("\n".join([*session.corrections, text]).encode())
                        <= 8192
                    ):
                        session.corrections.append(text[7:])
                        session.line("Steering queued.")
                    elif text in {"/todo", "/tasks"}:
                        session.line(session.tools.plan.render())
                    else:
                        name, _, value = text.partition(" ")
                        if name in worker_commands.LIVE:
                            try:
                                worker_commands.live(session, name, value.strip())
                            except ValueError as error:
                                session.line(str(error), "warning")
                        else:
                            session.line(
                                "Wait for the active turn or interrupt it with Esc.",
                                "warning",
                            )
                else:
                    if task:
                        await asyncio.gather(task, return_exceptions=True)
                    task = asyncio.create_task(session.act(text.strip()))
    finally:
        transport.close()
        if task and not task.done():
            task.cancel()
        if task:
            await asyncio.gather(task, return_exceptions=True)
        await session.close()


def main():
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, force=True)
    args = make_parser().parse_args(["tui", *sys.argv[1:]])
    try:
        store = Store(os.getenv("H2_DATABASE_URL") or default_database())
        try:
            asyncio.run(serve(args, store))
        finally:
            store.close()
    except (ValueError, ProviderError) as exc:
        send("fatal", text=str(exc))
    except (SQLAlchemyError, OSError, TypeError):
        send("fatal", text="The terminal session could not be opened.")


if __name__ == "__main__":
    main()
