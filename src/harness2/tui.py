"""A small, keyboard-first terminal chat over the standalone Harness² runtime."""

import argparse
import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from time import monotonic
from uuid import uuid4

from rich.syntax import Syntax
from rich.text import Text
from sqlalchemy.exc import SQLAlchemyError
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Markdown, Static, TextArea

from .cli import draft_diff
from .coding import CodingTools, attach
from .conversation import Conversation
from .demo import demonstrate
from .management import manage
from .models import (
    DEFAULT_THINKING,
    THINKING_HINTS,
    allowed_models,
    is_model_allowed,
    model_options,
    thinking_levels,
    thinking_options,
)
from .provider import ChatModel, ProviderError, list_models
from .sessions import LocalSession
from .standalone import bind_session, workspace_settings
from .store import Store

_COMMANDS = {
    "/help": "List commands and shortcuts",
    "/session": "Show the current session and draft",
    "/diff": "Compare the draft with its starting version",
    "/save": "NAME   Save this draft as an immutable version",
    "/versions": "List versions and the project default",
    "/promote": "NAME   Set the default for future sessions",
    "/new": "[VERSION]   Start fresh, optionally at a saved version",
    "/clean": "Start a fresh session at the empty baseline",
    "/resume": "[ID]   Pick a saved conversation or resume by ID",
    "/sessions": "Browse this project's conversations",
    "/compact": "[FOCUS]   Summarize older turns for the model",
    "/compress": "Alias for /compact",
    "/summary": "Read the saved conversation summary",
    "/older": "Show the previous page of this conversation",
    "/model": "[ID [THINKING]]   Pick a model and thinking level",
    "/clear": "Erase this saved conversation and keep its harness",
    "/demo": "Run the offline example in a temporary checkout",
    "/changes": "Review file changes made by file tools",
    "/undo": "Undo the last file transaction",
    "/fork": "[ID]   Branch this chat and harness",
    "/rename": "TITLE   Rename the conversation",
    "/retry": "Run the latest prompt again",
    "/recover": "Continue an interrupted task from its tool results",
    "/context": "Inspect history, recent model usage and cost",
    "/tools": "List the last task's tool calls and outcomes",
    "/harness": "Manage versions, learning and evaluation. Try /harness help",
    "/image": "PATH   Attach a PNG or JPEG to your next request",
    "/queue": "TASK   Queue a follow-up during an active request",
    "/steer": "MESSAGE   Redirect work at the next model or tool boundary",
    "/quit": "Close Harness²",
}
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_ACCENT = "#74d8c1"
_MUTED = "#99a4b2"


def _plain(text: str) -> str:
    """Strip terminal controls from provider output, paths and session labels."""
    return _CONTROL.sub("", text)


@dataclass
class Selector:
    """One open picker: saved conversations, models or thinking levels."""

    kind: str
    options: list[str]
    model: str = ""
    sessions: dict[str, dict] = field(default_factory=dict)

    @property
    def placeholder(self) -> str:
        return {
            "session": "Find a session by title or ID",
            "model": "Find a model",
            "thinking": "Choose a thinking level",
        }[self.kind]

    @property
    def hint(self) -> str:
        if self.kind == "session":
            return "↑ ↓ select   Enter resume   Esc back"
        return "↑ ↓ select   Enter confirm   Esc cancel"


class Composer(TextArea):
    """Compose a message. A pasted block stays editable until submitted."""

    def on_key(self, event: events.Key) -> None:
        key = event.key
        app = self.app
        if key == "enter":
            app.submit()
        elif key in {"ctrl+j", "shift+enter", "alt+enter"}:
            self.insert("\n")
        elif key in {"up", "down"} and app.choices:
            app.choose(-1 if key == "up" else 1)
        elif key == "tab" and app.choices:
            app.complete()
        elif key in {"up", "down"} and "\n" not in self.text:
            app.recall(-1 if key == "up" else 1)
        else:
            return
        event.prevent_default()
        event.stop()


class HarnessApp(App):
    """One workspace with switchable, durable conversations."""

    ENABLE_COMMAND_PALETTE = False
    TITLE = "Harness²"
    BINDINGS = (
        Binding("ctrl+c,escape", "interrupt", priority=True),
        Binding("ctrl+d", "close", priority=True),
        Binding("ctrl+r", "sessions", priority=True),
        Binding("ctrl+n", "new", priority=True),
        Binding("pageup", "scroll(-1)", priority=True),
        Binding("pagedown", "scroll(1)", priority=True),
        Binding("ctrl+end", "latest", priority=True),
    )
    CSS = """
    Screen { background: #16191e; color: #e2e6eb; }
    #bar { height: 1; margin: 1 2 0 2; }
    #name { width: 1fr; height: 1; }
    #pin { width: auto; max-width: 50%; color: #adbac9; height: 1; }
    #chat { padding: 0 2 1 2; scrollbar-size: 1 1; scrollbar-color: #546271;
            scrollbar-background: #16191e; }
    #chat > Static { height: auto; }
    .message { margin-top: 1; }
    .user { background: #202a31; color: #e0f5ee; padding: 0 1; border-left: thick #74d8c1; }
    .note { color: #a4adbb; }
    .warning { color: #f4be74; }
    .error { color: #ff928c; }
    .success { color: #74d8c1; }
    .tool { color: #aab7c6; padding-left: 1; }
    .preview { color: #bac4d0; }
    Markdown { background: transparent; padding: 0; margin: 1 0 0 0; color: #e2e6eb; }
    Markdown MarkdownFence { background: #20262f; margin: 0; padding: 0 1; }
    Markdown MarkdownH1, Markdown MarkdownH2 { border: none; padding: 0; color: #74d8c1; }
    #choices { margin: 0 2; padding: 0 1; height: auto; max-height: 40%;
               background: #20272e; }
    #activity { height: 1; padding: 0 2; color: #74d8c1; }
    #entry { margin: 0 1; height: auto; border-top: solid #46736e;
             border-bottom: solid #34434a; }
    #chevron { width: 3; height: 1; text-align: center; color: #74d8c1; text-style: bold; }
    #prompt { height: auto; min-height: 1; max-height: 6; padding: 0; border: none;
              scrollbar-size: 1 1; background: transparent; color: #f6f7fa; }
    #prompt:focus { border: none; }
    #prompt .text-area--placeholder { color: #8b95a4; }
    #footer { margin: 0 2; height: 1; color: #99a4b2; }
    #model { width: 1fr; height: 1; }
    #hints { width: auto; height: 1; }
    """

    def __init__(self, args: argparse.Namespace, store: Store):
        super().__init__()
        self.args = args
        self.store = store
        self.workspace, self.catalog, self.project = workspace_settings(args)
        self.model_id = args.model or os.getenv("H2_MODEL")
        self.reasoning_effort = getattr(args, "reasoning_effort", None) or os.getenv(
            "H2_REASONING_EFFORT"
        )
        self.selector: Selector | None = None
        self.prompts: list[str] = []
        self.position = 0
        self.unsent = ""
        self.choices: list[str] = []
        self.choice = 0
        self.job: asyncio.Task | None = None
        self.preview: Static | None = None
        self.partial = ""
        self.activity = ""
        self.started = 0.0
        self.queue = []
        self.corrections = []
        self.approval = None
        self.tool_rows = {}
        self._bind(args)
        self.attachment = attach(args.image) if args.image else None

    def _bind(self, options: argparse.Namespace, grant=None) -> None:
        grant = grant or bind_session(
            options, self.store, self.project, sorted(self.catalog)
        )
        session = LocalSession(self.store, grant)
        tools = CodingTools(
            self.args, self.store, grant, self.workspace, self.catalog, self.approve
        )
        self.attachment = None
        snapshot = session.inspect()
        head = self.store.head(self.project)
        conversation = Conversation(self.store, grant)
        self.tools, self.snapshot, self.head = tools, snapshot, head
        # A resumed conversation keeps the model and thinking level it used
        # unless the command line overrides them. A fresh one inherits the
        # current selection.
        saved = self.store.model_settings(grant["session_id"])
        if saved is not None:
            if options.model is None:
                self.model_id = saved["model"]
            if options.reasoning_effort is None:
                effort = saved["reasoning_effort"]
                if effort is not None and effort not in thinking_levels(
                    self.model_id, self.provider
                ):
                    effort = None
                self.reasoning_effort = effort
        self._sync_model()
        self.conversation = conversation
        self.prompts = [t["prompt"] for t in conversation.turns]
        self.position = len(self.prompts)
        self.unsent = ""

    def _sync_model(self) -> None:
        """Keep subagents and compaction on the model chosen for this session."""
        self.tools.model_id = self.model_id
        self.tools.reasoning_effort = self.reasoning_effort

    @property
    def history(self) -> list[dict]:
        return self.conversation.history

    def compose(self) -> ComposeResult:
        folder = str(self.workspace)
        if self.workspace.is_relative_to(Path.home()):
            folder = str(Path("~") / self.workspace.relative_to(Path.home()))
        with Horizontal(id="bar"):
            yield Static(
                Text.assemble(
                    ("Harness²  ", f"bold {_ACCENT}"), (_plain(folder), _MUTED)
                ),
                id="name",
            )
            yield Static(id="pin", markup=False)
        yield VerticalScroll(id="chat", can_focus=False)
        yield Static(id="choices", markup=False)
        yield Static(id="activity", markup=False)
        with Horizontal(id="entry"):
            yield Static("›", id="chevron")
            yield Composer(
                id="prompt",
                highlight_cursor_line=False,
                placeholder="Ask about this codebase or type / for commands",
            )
        with Horizontal(id="footer"):
            yield Static(id="model", markup=False)
            yield Static(id="hints", markup=False)

    def on_mount(self) -> None:
        self.chat = self.query_one("#chat", VerticalScroll)
        self.editor = self.query_one(Composer)
        self.menu = self.query_one("#choices", Static)
        self.menu.display = False
        self.chat.anchor()
        self.editor.focus()
        self.refresh_status()
        self.set_interval(0.12, self.tick)
        self.restore_chat()
        if not self.model_id or not self.args.base_url:
            self.line(
                "Try /demo offline. For live chat, launch with H2_BASE_URL and H2_MODEL set.",
                "warning message",
            )
        elif not self.conversation.count:
            self.line(
                "Type a task to begin. Ctrl+R resumes a session. Ctrl+N starts a new one.",
                "note",
            )

    def restore_chat(self) -> None:
        self.session_label()
        if self.tools.journal.interrupted:
            self.line(
                "Unfinished task  ·  /tools to inspect  ·  /recover to continue",
                "warning",
            )
        c = self.conversation
        self.earliest = c.turns[0]["seq"] if c.turns else 1
        if self.earliest > 1:
            self.paging_label = self.line(
                f"{self.earliest - 1} earlier turns available. Use /older to show more."
            )
        for turn in c.turns:
            self.line(turn["prompt"], "message user")
            self.chat.mount(Markdown(_plain(turn["answer"]), open_links=False))
        if c.through:
            self.line(
                f"Context summarized through turn {c.through}. Use /summary to read it."
            )
        self.chat.anchor()

    async def older(self) -> None:
        if self.earliest <= 1:
            raise ValueError("All earlier messages are already visible.")
        page = self.store.chat(self.conversation.session_id, before=self.earliest)
        widgets = []
        for turn in page["turns"]:
            widgets.extend(
                [
                    Static(
                        _plain(turn["prompt"]), markup=False, classes="message user"
                    ),
                    Markdown(_plain(turn["answer"]), open_links=False),
                ]
            )
        if widgets:
            self.earliest = page["turns"][0]["seq"]
            await self.chat.mount(*widgets, after=self.paging_label)
            if self.earliest > 1:
                self.paging_label.update(
                    f"{self.earliest - 1} earlier turns available. Use /older to show more."
                )
            else:
                await self.paging_label.remove()
            self.chat.anchor(False)
            self.chat.scroll_home(animate=False)

    def session_label(self) -> None:
        s = self.snapshot
        name = self.args.project or self.workspace.name
        self.line(f"{name}  ·  {s['mode']}  ·  {s['session_id']}", "note message")

    def refresh_status(self) -> None:
        s = self.snapshot
        pin = s["version"] + (" *" if s["spec"] != s["base_spec"] else "")
        if s["frozen"]:
            pin += " · frozen"
        access = "write" if self.args.write else "read only"
        if self.args.shell:
            access += " + shell"
        if self.attachment:
            access += " · image"
        self.query_one("#pin", Static).update(_plain(f"{pin}  ·  {access}"))
        label = self.model_id or "No model configured"
        if self.reasoning_effort:
            label += f"  ·  thinking {self.reasoning_effort}"
        self.query_one("#model", Static).update(_plain(label))
        self._hints()

    def _hints(self) -> None:
        if self.selector is not None:
            hint = self.selector.hint
        elif self.approval is not None:
            hint = "allow + Enter or Enter to deny"
        elif self.job:
            hint = "/steer   Enter queue   Esc stop"
        elif self.size.width < 66:
            hint = "/ help"
        else:
            hint = "Enter send   Ctrl+J newline   / commands"
        self.query_one("#hints", Static).update(hint)

    def on_resize(self) -> None:
        if hasattr(self, "editor"):
            self._hints()

    def line(self, content: str, style: str = "note message") -> Static:
        item = Static(_plain(content), markup=False, classes=style)
        self.chat.mount(item)
        return item

    def tick(self) -> None:
        if self.job:
            elapsed = monotonic() - self.started
            dot = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"[int(elapsed * 9) % 10]
            self.query_one("#activity", Static).update(
                f"{dot}  {self.activity}  {elapsed:.0f}s"
            )

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        value = event.text_area.text
        if self.selector is not None:
            query = value.casefold()
            matches = [
                option
                for option in self.selector.options
                if query in option.casefold()
                or query
                in self.selector.sessions.get(option, {}).get("title", "").casefold()
            ]
        else:
            matches = (
                [c for c in _COMMANDS if c.startswith(value)]
                if value.startswith("/")
                else []
            )
        if self.choices != matches:
            self.choices = matches
            self.choice = 0
            self.choose(0)

    def choose(self, step: int) -> None:
        self.menu.display = bool(self.choices) or self.selector is not None
        if not self.choices:
            self.menu.update("No matching options")
            return
        self.choice = (self.choice + step) % len(self.choices)
        count = max(1, min(6, self.size.height // 3))
        if self.selector is not None:
            if self.selector.kind == "session":
                count = max(1, count // 2)
            else:
                count = max(1, min(10, self.size.height // 2))
        start = max(0, self.choice - count + 1)
        rows = Text()
        for index, command in enumerate(self.choices[start : start + count], start):
            if index > start:
                rows.append("\n")
            selected = index == self.choice
            if self.selector is not None and self.selector.kind == "session":
                row = self.selector.sessions[command]
                date = datetime.fromtimestamp(row["updated_at"]).strftime("%b %d %H:%M")
                title = _plain(row["title"])
                rows.append(
                    ("› " if selected else "  ") + title,
                    style=f"bold {_ACCENT}" if selected else "default",
                )
                rows.append(
                    f"\n  {date} · {row['count']} turns · {command} · {row['version']}",
                    style=_MUTED,
                )
                continue
            if self.selector is not None:
                note = (
                    "  current"
                    if self.selector.kind == "model" and command == self.model_id
                    else THINKING_HINTS.get(command, "")
                    if self.selector.kind == "thinking"
                    else ""
                )
                rows.append(
                    ("› " if selected else "  ") + command.ljust(14),
                    style=f"bold {_ACCENT}" if selected else "default",
                )
                rows.append(("  ·  " + note) if note else "", style=_MUTED)
                continue
            rows.append(
                ("› " if selected else "  ") + command.ljust(12),
                style=f"bold {_ACCENT}" if selected else _MUTED,
            )
            rows.append(_COMMANDS[command], style="bold" if selected else _MUTED)
        rows.no_wrap = True
        rows.overflow = "ellipsis"
        self.menu.update(rows)

    def enter_text(self, value: str) -> None:
        self.editor.load_text(value)
        self.editor.move_cursor(self.editor.document.end)

    def complete(self) -> None:
        if self.selector is not None:
            return
        self.enter_text(self.choices[self.choice] + " ")

    def recall(self, step: int) -> None:
        if self.position == len(self.prompts):
            self.unsent = self.editor.text
        self.position = min(len(self.prompts), max(0, self.position + step))
        self.enter_text(
            self.unsent
            if self.position == len(self.prompts)
            else self.prompts[self.position]
        )

    def action_scroll(self, direction: int) -> None:
        self.chat.scroll_relative(
            y=direction * max(1, self.chat.size.height - 2), animate=False
        )

    def action_latest(self) -> None:
        self.chat.anchor()

    def action_sessions(self) -> None:
        if self.job or self.selector is not None:
            return
        try:
            self.open_sessions()
        except SQLAlchemyError:
            self.line("Could not load saved sessions.", "error message")

    def action_new(self) -> None:
        if not self.job and self.selector is None and not self.editor.text:
            self.enter_text("/new")
            self.submit()

    def open_sessions(self) -> None:
        sessions = self.tools.journal.picker(self.project)
        if not sessions:
            self.line("No saved conversations for this project yet.")
            return
        rows = {row["session_id"]: row for row in sessions}
        self.open_selector("session", list(rows), sessions=rows)

    def open_selector(
        self,
        kind: str,
        options: list[str],
        *,
        model: str = "",
        sessions: dict[str, dict] | None = None,
    ) -> None:
        self.selector = Selector(kind, list(options), model, sessions or {})
        self.modal_input = self.editor.text
        self.original_placeholder = self.editor.placeholder
        self.editor.placeholder = self.selector.placeholder
        self.enter_text("")
        self.choices = list(options)
        self.choice = 0
        self.choose(0)
        self._hints()

    def close_selector(self, restore: bool = False) -> None:
        self.selector = None
        self.editor.placeholder = self.original_placeholder
        self.choices = []
        self.choose(0)
        self.enter_text(self.modal_input if restore else "")
        self._hints()

    def choose_model(self, model_id: str) -> None:
        """Move from the model picker to its thinking levels, or apply directly."""
        options = thinking_options(model_id, self.provider)
        if len(options) > 1:
            self.open_selector("thinking", list(options), model=model_id)
        else:
            self.apply_model(model_id, DEFAULT_THINKING)

    @property
    def provider(self) -> str:
        return os.environ.get("H2_PROVIDER", "chat")

    def apply_model(self, model_id: str, thinking: str = DEFAULT_THINKING) -> None:
        """Validate and use a model and thinking level for this session."""
        effort = None if thinking == DEFAULT_THINKING else thinking
        levels = thinking_levels(model_id, self.provider)
        if effort is not None and effort not in levels:
            valid = ", ".join((DEFAULT_THINKING, *levels))
            raise ValueError(
                f"Thinking level {effort!r} is not supported by {model_id}. "
                f"Choose from: {valid}"
            )
        if not self.args.base_url:
            raise ValueError("Set H2_BASE_URL before starting Harness².")
        self._make_model(model_id, effort)  # validate the endpoint and settings
        self.model_id = model_id
        self.reasoning_effort = effort
        self._sync_model()
        self.store.set_model_settings(self.snapshot["session_id"], model_id, effort)
        self.line(
            f"Model  {model_id}  ·  thinking {effort or DEFAULT_THINKING}",
            "success message",
        )
        self.refresh_status()

    async def available_models(self) -> list[str]:
        """Configured model IDs plus what the endpoint currently advertises."""
        configured = model_options(self.model_id)
        if not self.args.base_url:
            return configured
        try:
            discovered = await list_models(
                self.args.base_url,
                api_key=os.getenv("H2_API_KEY"),
                provider=self.provider,
            )
        except (ProviderError, ValueError):
            discovered = []
        return model_options(self.model_id, discovered)

    def action_interrupt(self) -> None:
        if self.selector is not None:
            self.close_selector(restore=True)
        elif self.job:
            self.job.cancel()
        elif self.editor.text:
            self.enter_text("")
            self.position = len(self.prompts)
        else:
            self.editor.focus()

    def action_close(self) -> None:
        if self.job:
            self.action_interrupt()
        else:
            self.exit()

    def submit(self) -> None:
        prompt = self.editor.text.strip()
        if self.approval is not None:
            if not self.approval.done():
                self.approval.set_result(prompt == "allow")
            self.enter_text("")
            return
        if self.selector is not None:
            if not self.choices:
                return
            option = self.choices[self.choice]
            kind, model = self.selector.kind, self.selector.model
            self.close_selector()
            if kind == "session":
                prompt = "/resume " + option
            else:
                try:
                    if kind == "model":
                        self.choose_model(option)
                    else:
                        self.apply_model(model, option)
                except ValueError as error:
                    self.line(str(error), "error message")
                return
        if self.job:
            if (
                prompt.startswith("/steer ")
                and len(prompt.encode())
                + sum(len(c.encode()) + 1 for c in self.corrections)
                <= 8192
            ):
                self.corrections.append(prompt[7:])
                self.line("Steering  ·  " + prompt[7:], "warning")
            elif prompt and (
                not prompt.startswith("/") or prompt.startswith("/queue ")
            ):
                self.queue.append(prompt.removeprefix("/queue "))
                self.line(f"Queued follow-up {len(self.queue)}", "note")
            else:
                return
            self.enter_text("")
            return
        if not prompt:
            return
        if self.choices and prompt not in _COMMANDS and prompt.startswith("/"):
            self.complete()
            return
        self.prompts = [*self.prompts[-99:], prompt]
        self.position = len(self.prompts)
        self.enter_text("")
        self.chat.anchor()
        self.started = monotonic()
        self.activity = "Working"
        self.job = asyncio.create_task(self._drain(prompt))
        self.job.add_done_callback(self.finished)
        self._hints()

    async def approve(self, name, args):
        previous = self.editor.text
        self.enter_text("")
        self.activity = "Awaiting approval"
        self.approval = asyncio.get_running_loop().create_future()
        self.line(
            f"Allow {name} once?\n"
            + json.dumps(args, ensure_ascii=True)
            + "\nType allow to approve. Enter denies.",
            "warning message",
        )
        self.chat.anchor()
        self._hints()
        try:
            return await self.approval
        finally:
            self.approval = None
            self.enter_text(previous)
            self._hints()

    async def _drain(self, prompt):
        await self._handle(prompt)
        while (
            self.queue and not self.tools.journal.interrupted and not self.corrections
        ):
            task = self.queue.pop(0)
            self.prompts.append(task)
            self.position = len(self.prompts)
            await self.run_prompt(task)

    def steering(self):
        if not self.corrections:
            return None
        message = "\n".join(self.corrections)
        self.corrections.clear()
        return message

    async def branch(self, name, *, frozen=False):
        grant = self.store.fork_chat(self.snapshot["session_id"], name, frozen=frozen)
        self._bind(self.args, grant)
        await self.chat.remove_children()
        self.restore_chat()

    def finished(self, task: asyncio.Task) -> None:
        self.job = None
        if not self.is_running:
            return
        self.drop_preview()
        if self.queue or self.corrections:
            pending = [*self.corrections, *self.queue, self.editor.text]
            self.enter_text("\n".join(filter(None, pending)))
            self.queue.clear()
            self.corrections.clear()
        self.tool_rows.clear()
        self.query_one("#activity", Static).update("")
        if task.cancelled():
            self.line(
                "Cancelled. Earlier edits and draft changes are kept.",
                "warning message",
            )
        elif error := task.exception():
            if isinstance(error, (ValueError, ProviderError)):
                message = str(error)
            elif isinstance(error, SQLAlchemyError):
                message = "Database operation failed."
            else:
                message = f"Task stopped ({type(error).__name__})."
            self.line(message, "error message")
        self.refresh_status()
        self.editor.focus()

    async def on_unmount(self) -> None:
        if self.job:
            self.job.cancel()
            await asyncio.gather(self.job, return_exceptions=True)

    async def _handle(self, prompt: str) -> None:
        if prompt.startswith("/"):
            name, _, value = prompt.partition(" ")
            await self.command(name, value.strip())
            return
        await self.run_prompt(prompt)

    async def run_prompt(self, prompt, *, recover=False):
        if not self.model_id or not self.args.base_url:
            self.line(
                "Set H2_BASE_URL and H2_MODEL before launch, or try /demo. ↑ recalls your prompt.",
                "warning message",
            )
            return
        model = self.make_model(self.model_id)
        if self.args.auto_compact and self.conversation.needs_compaction(
            self.snapshot["spec"], self.tools.journal, model
        ):
            await self.compact("")
        self.line(prompt, "message user")
        try:
            self._sync_model()
            image, self.attachment = self.attachment, None
            result = await self.tools.run(
                model,
                self.conversation,
                prompt,
                self.report,
                steering=self.steering,
                recover=recover,
                image=image,
            )
        finally:
            self.snapshot = await self.tools.snapshot()
        self.drop_preview()
        if result["status"] == "completed":
            await self.chat.mount(Markdown(_plain(result["text"]), open_links=False))
        else:
            self.line("Blocked · " + result["text"], "error message")

    async def compact(self, focus: str) -> None:
        if not self.model_id or not self.args.base_url:
            raise ValueError("Compression needs H2_MODEL and H2_BASE_URL.")
        self.activity = "Compressing conversation"
        await self.conversation.compact(
            self.make_model(self.model_id, stream=False), focus
        )
        self.line(
            f"Summarized through turn {self.conversation.through}  ·  /summary to review",
            "success message",
        )

    def make_model(self, model_id: str, *, stream: bool = True) -> ChatModel:
        return self._make_model(model_id, self.reasoning_effort, stream=stream)

    def _make_model(
        self, model_id: str, effort: str | None, *, stream: bool = True
    ) -> ChatModel:
        return ChatModel(
            base_url=self.args.base_url,
            model=model_id,
            api_key=os.getenv("H2_API_KEY"),
            reasoning_effort=effort,
            on_delta=self.delta if stream and not self.args.no_stream else None,
        )

    async def delta(self, chunk: str) -> None:
        if self.preview is None:
            self.preview = self.line("", "preview message")
        self.activity = "Drafting · unverified"
        self.partial += _plain(chunk)
        self.preview.update(self.partial)

    def drop_preview(self) -> None:
        if self.preview is not None:
            self.preview.remove()
            self.preview = None
            self.partial = ""

    async def report(self, event: dict) -> None:
        kind = event["type"]
        if kind == "request":
            self.activity = f"Thinking · turn {event['turn']}"
        elif kind == "tool":
            self.drop_preview()
            self.activity = event["name"]
            label = event["name"] + "  " + event.get("path", "")
            self.tool_rows.setdefault((event["name"], event.get("path")), []).append(
                self.line("· " + label, "tool")
            )
        elif kind == "tool_result":
            ok = event["ok"]
            label = event.get("summary") or event["name"]
            if path := event.get("path"):
                label += "  " + path
            if error := event.get("error"):
                label += "  ·  " + error
            if ok and event["name"] in {"propose_patch", "revert"}:
                label += "  ·  /diff to review"
            pending_rows = self.tool_rows.get((event["name"], event.get("path")), [])
            row = pending_rows.pop(0) if pending_rows else self.line("", "tool")
            row.update(
                Text(
                    _plain(("✓ " if ok else "× ") + label),
                    style=_MUTED if ok else "#ff928c",
                )
            )
        elif kind == "steering":
            self.drop_preview()
        elif kind == "diagnostics":
            for item in event["items"]:
                self.line(item["output"][-4096:], "note")
        elif kind == "rollback":
            self.line(
                "Reverted failing harness patch. Completion remains blocked.",
                "warning message",
            )
        elif kind == "planning":
            self.drop_preview()
            self.line("Plan  " + event["text"])
        elif kind == "policy":
            self.snapshot = await self.tools.snapshot()
            self.refresh_status()
        elif kind == "checks":
            self.drop_preview()
        elif kind == "repair":
            self.line("Repairing after failed checks", "warning")
        for item in event.get("receipts", []):
            self.line(
                ("✓ " if item["ok"] else "× ") + item["name"],
                "success" if item["ok"] else "error",
            )

    async def command(self, name: str, value: str) -> None:
        if name not in _COMMANDS:
            raise ValueError("Unknown command. Type /help to see the list.")
        if name in {"/save", "/promote"} and not value:
            raise ValueError(f"Usage  {name} " + _COMMANDS[name])
        if value and name not in {
            "/save",
            "/resume",
            "/promote",
            "/new",
            "/model",
            "/compact",
            "/compress",
            "/rename",
            "/image",
            "/harness",
            "/fork",
        }:
            raise ValueError(f"{name} takes no arguments.")
        s = self.snapshot
        match name:
            case "/quit":
                self.exit()
            case "/queue" | "/steer":
                raise ValueError("Use /queue TASK or /steer MESSAGE during a task.")
            case "/harness":
                await manage(self, value)
            case "/undo":
                self.line(await self.tools.files.undo())
            case "/changes":
                diff = await self.tools.files.changes()
                if diff:
                    self.chat.mount(
                        Static(
                            Syntax(
                                _plain(diff),
                                "diff",
                                word_wrap=True,
                                background_color="default",
                            ),
                            classes="message",
                        )
                    )
                else:
                    self.line("No tracked changes.")
            case "/fork":
                await self.branch(value or uuid4().hex)
            case "/rename":
                self.store.rename_chat(
                    s["session_id"], self.conversation.generation, value
                )
                self.line("Renamed conversation to " + value)
            case "/context":
                usage = self.tools.journal.data.get("usage", {})
                window = (
                    getattr(self.make_model(self.model_id), "context_window", None)
                    if self.model_id and self.args.base_url
                    else None
                )
                info = {
                    "history_messages": len(
                        self.tools.journal.context(
                            self.conversation.turns, self.conversation.through
                        )
                    ),
                    "window_tokens": window or "unspecified",
                    "summarized_turns": self.conversation.through,
                    "last_task": usage,
                    "failed_checks": self.tools.journal.data.get("failures", {}),
                }
                self.line(json.dumps(info, indent=2, default=str))
            case "/image":
                self.attachment = attach(value) if value else None
                self.line(
                    "Image attached for next prompt."
                    if value
                    else "Attachment cleared."
                )
            case "/tools":
                records = self.tools.journal.data.get("tools", [])
                self.line(
                    "\n".join(
                        r["call"]["function"]["name"]
                        + "  "
                        + (r["result"] or "Outcome unknown")[:512]
                        for r in records
                    )
                    or "No tool calls yet."
                )
            case "/retry" | "/recover":
                j = self.tools.journal
                prompt = j.data.get("prompt")
                if not prompt or (name == "/recover" and not j.interrupted):
                    raise ValueError("No matching task to continue.")
                await self.run_prompt(prompt, recover=name == "/recover")
            case "/help":
                self.line(
                    "\n".join(f"{cmd:12}{desc}" for cmd, desc in _COMMANDS.items())
                    + "\n\n↑ ↓ history or selection   Tab complete   Ctrl+J newline\nPgUp PgDn scroll   Ctrl+End latest   Ctrl+N new   Ctrl+R resume   Esc cancel   Ctrl+D exit"
                )
            case "/sessions" | "/resume" if not value:
                self.open_sessions()
            case "/compact" | "/compress":
                await self.compact(value)
            case "/summary":
                self.line(
                    self.conversation.summary or "This conversation has no summary yet."
                )
            case "/older":
                await self.older()
            case "/clear":
                self.tools.journal.clear()
                self.conversation.clear()
                self.earliest = 1
                self.prompts.clear()
                self.unsent = ""
                self.position = 0
                await self.chat.remove_children()
                self.line("Chat cleared. Harness kept.")
            case "/demo":
                self.activity = "Offline demo"

                def output(text):
                    style = (
                        "error"
                        if "FAIL" in text
                        else "success"
                        if "PASS" in text
                        else "note"
                    )
                    self.line(text, style)

                await demonstrate(output)
            case "/model":
                if value:
                    model_id, _, level = value.partition(" ")
                    if not is_model_allowed(model_id, self.model_id):
                        allowed = ", ".join(sorted(allowed_models() or ()))
                        raise ValueError(
                            f"{model_id} is not in H2_ALLOWED_MODELS"
                            + (f". Choose from: {allowed}" if allowed else "")
                        )
                    self.apply_model(model_id, level.strip() or DEFAULT_THINKING)
                else:
                    models = await self.available_models()
                    if not models:
                        raise ValueError(
                            "No models available. Set H2_MODEL or H2_ALLOWED_MODELS."
                        )
                    self.open_selector("model", models)
            case "/session":
                self.snapshot = s = await self.tools.snapshot()
                self.line(
                    f"{self.project}  ·  {s['session_id']}\n"
                    f"{self.conversation.count} turns  ·  {self.conversation.through} summarized\n"
                    f"{s['mode']}  ·  {s['version']}  ·  {s['accepted_patches']}/{s.get('learning_budget', {}).get('total', 2)} patches\n"
                    + json.dumps(s["spec"], ensure_ascii=False, indent=2)
                )
            case "/diff":
                self.snapshot = await self.tools.snapshot()
                diff = draft_diff(self.snapshot)
                if diff:
                    self.chat.mount(
                        Static(
                            Syntax(
                                _plain(diff),
                                "diff",
                                word_wrap=True,
                                background_color="default",
                            ),
                            classes="message",
                        )
                    )
                else:
                    self.line("No changes to this harness.")
            case "/versions":
                self.head = self.store.head(self.project)
                rows = [
                    f"Default  {self.head['name']}  ·  generation {self.head['generation']}"
                ]
                rows.extend(
                    f"{v['name']}   {v['digest'][:12]}"
                    for v in self.store.versions(self.project)
                )
                self.line("\n".join(rows))
            case "/save":
                self.store.save(s["session_id"], value, s["digest"])
                self.line(
                    f"Saved {value}  ·  /promote {value} to make it the project default.",
                    "success message",
                )
            case "/promote":
                self.head = self.store.promote(
                    self.project, value, self.head["generation"]
                )
                self.line(
                    f"New project sessions now start at {value}. Current session unchanged.",
                    "success message",
                )
            case "/clean" | "/new" | "/resume":
                options = argparse.Namespace(**vars(self.args))
                options.session = None
                options.clean = name == "/clean"
                options.version = value if name == "/new" and value else None
                options.resume = value if name == "/resume" else None
                if options.resume:
                    options.frozen = False
                    options.learning_budget = None
                if name == "/new" and value.startswith("--session "):
                    options.session = value.removeprefix("--session ").strip()
                    options.version = None
                self._bind(options)
                await self.chat.remove_children()
                self.restore_chat()
