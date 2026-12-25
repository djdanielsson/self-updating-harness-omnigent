"""A small, keyboard-first terminal chat over the standalone Harness² runtime."""

import argparse
import asyncio
import json
import os
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from time import monotonic

from rich.style import Style
from rich.syntax import Syntax
from rich.text import Text
from sqlalchemy.exc import SQLAlchemyError
from textual import events
from textual.app import App, ComposeResult
from textual.color import Color
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Collapsible, Markdown, Static, TextArea

from . import worker_commands
from .cli import draft_diff
from .coding import CodingTools, attach, attach_image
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
from .routes import Fallback, auth, profiles
from .sessions import LocalSession
from .standalone import bind_session, model_selection, workspace_settings
from .store import Store
from .terminal_commands import COMMANDS, run_command
from .terminal_ui import (
    HARNESS_THEME,
    ContextUsage,
    TerminalSettings,
    clipboard_image,
    configured_context_window,
    conversation_bytes,
    file_reference,
    file_reference_at,
    match_files,
    shortcut,
)
from .timeline import clear_session, fork_session
from .worker_pool import label as worker_label
from .worktrees import session_workspace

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
    **COMMANDS,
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


class ToolResult(Collapsible):
    """A tool activity row with operator-expandable, plain-text details."""

    def __init__(self, label: str, *, collapsed: bool = True) -> None:
        self.details = Static("Running…", markup=False, classes="tool-details")
        super().__init__(
            self.details,
            title=Text(_plain(label)),
            collapsed=collapsed,
            collapsed_symbol="›",
            expanded_symbol="⌄",
            classes="tool-result",
        )

    def finish(self, label: str, result: str | dict | None, *, ok: bool | None) -> None:
        prefix = "" if ok is None else ("✓ " if ok else "× ")
        self.title = Text(_plain(prefix + label))
        self.set_class(ok is False, "tool-failed")
        if isinstance(result, str) and result.lstrip().startswith("{"):
            try:
                result = json.loads(result)
            except (ValueError, RecursionError):
                pass
        if isinstance(result, dict):
            multiline = {
                key: value
                for key, value in result.items()
                if isinstance(value, str) and "\n" in value
            }
            fields = {
                key: value for key, value in result.items() if key not in multiline
            }
            sections = (
                [json.dumps(fields, ensure_ascii=False, indent=2)] if fields else []
            )
            sections.extend(f"{key}\n{value}" for key, value in multiline.items())
            result = "\n\n".join(sections)
        self.details.update(
            _plain(str(result)) if result is not None else _plain(label)
        )


class Composer(TextArea):
    """Compose a message. A pasted block stays editable until submitted."""

    BINDINGS = (shortcut("paste_image"),)

    async def action_paste_image(self) -> None:
        app = self.app
        if app.selector is not None or app.approval is not None:
            self.action_paste()
            return
        try:
            raw = await clipboard_image()
            if raw is None:
                self.action_paste()
                return
            app.attachment = attach_image(raw)
        except ValueError as error:
            app.line(str(error), "warning message")
            return
        app.line("Clipboard image attached for next prompt.")
        app.refresh_status()

    def on_key(self, event: events.Key) -> None:
        key = event.key
        app = self.app
        # Keep editing keys on the composer's event queue. Priority bindings
        # can overtake earlier characters delivered in the same terminal read.
        if key in app.settings.keys("submit"):
            app.submit()
        elif key in app.settings.keys("newline"):
            self.replace("\n", *self.selection, maintain_selection_offset=False)
        elif (
            key in app.settings.keys("complete")
            and app.choices
            and app.selector is None
        ):
            app.complete()
        elif key in {"up", "down"} and app.choices:
            app.choose(-1 if key == "up" else 1)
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
        shortcut("interrupt"),
        shortcut("close"),
        shortcut("sessions"),
        shortcut("new"),
        shortcut("page_up", "scroll(-1)"),
        shortcut("page_down", "scroll(1)"),
        shortcut("latest"),
        shortcut("toggle_tools"),
    )
    CSS = """
    Screen { background: $background; color: $foreground; }
    #bar { height: 1; margin: 1 2 0 2; }
    #name { width: 1fr; height: 1; }
    #pin { width: auto; max-width: 50%; color: $text-muted; height: 1; }
    #chat { padding: 0 2 1 2; scrollbar-size: 1 1; }
    #chat > Static { height: auto; }
    .message { margin-top: 1; }
    .user { background: $panel; color: $foreground; padding: 0 1; border-left: thick $primary; }
    .note, .preview { color: $text-muted; }
    .warning { color: $warning; }
    .error { color: $error; }
    .success { color: $success; }
    .tool-result { background: transparent; border: none; padding: 0; }
    .tool-result > Contents { padding: 0 1 0 3; background: $surface; }
    .tool-result CollapsibleTitle { color: $text-muted; }
    .tool-result.tool-failed CollapsibleTitle { color: $error; }
    .tool-details { height: auto; }
    Markdown { background: transparent; padding: 0; margin: 1 0 0 0; color: $foreground; }
    Markdown MarkdownFence { background: $surface; margin: 0; padding: 0 1; }
    Markdown MarkdownH1, Markdown MarkdownH2 { border: none; padding: 0; color: $primary; }
    #choices { margin: 0 2; padding: 0 1; height: auto; max-height: 40%; background: $surface; }
    #todos { margin: 0 2; height: 1; text-wrap: nowrap; text-overflow: ellipsis; color: $primary; }
    #activity-bar { margin: 0 2; height: 1; }
    #activity { height: 1; width: 1fr; color: $primary; }
    #entry { margin: 0 1; height: auto; border-top: solid $primary 45%;
             border-bottom: solid $primary 25%; }
    #chevron { width: 3; height: 1; text-align: center; color: $primary; text-style: bold; }
    #prompt { height: auto; min-height: 1; max-height: 6; padding: 0; border: none;
              scrollbar-size: 1 1; background: transparent; color: $foreground; }
    #prompt:focus { border: none; }
    #prompt .text-area--placeholder { color: $text-muted; }
    #footer { margin: 0 2; height: 1; color: $text-muted; }
    #model { width: 1fr; height: 1; text-overflow: ellipsis; text-wrap: nowrap; }
    #hints, #usage { width: auto; height: 1; color: $text-muted; }
    """

    def __init__(self, args: argparse.Namespace, store: Store):
        super().__init__()
        self.settings = TerminalSettings.load()
        self.register_theme(HARNESS_THEME)
        self.theme = self.settings.theme
        self.set_keymap(
            {
                key: combo
                for key, combo in self.settings.shortcuts.items()
                if key not in {"submit", "newline", "complete"}
            }
        )
        self.args = args
        self.store = store
        self.workspace, self.catalog, self.project = workspace_settings(args)
        self.root_workspace = self.workspace
        self.profiles = profiles(args.profiles, self.root_workspace)
        self.profile = None
        self.route_name = "default"
        self.backup = None
        self.initial_url = args.base_url
        self.session_routes = {}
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
        self.file_completion: tuple[int, int, int] | None = None
        self.completion_paths: list[str] | None = None
        self.job: asyncio.Task | None = None
        self.preview: Static | None = None
        self.partial = ""
        self.activity = ""
        self.started = 0.0
        self.queue = []
        self.corrections = []
        self.approval = None
        self.tool_rows = {}
        self.expand_tools = False
        self._bind(args)
        self.attachment = attach(args.image) if args.image else None

    def _bind(self, options: argparse.Namespace, grant=None) -> None:
        grant = grant or bind_session(
            options, self.store, self.project, sorted(self.catalog)
        )
        session = LocalSession(self.store, grant)
        workspace = session_workspace(
            self.store,
            grant["session_id"],
            self.root_workspace,
            enabled=options.worktree and not options.resume,
            start_from=self.workspace
            if hasattr(self, "tools") and options.worktree
            else None,
        )
        tools = CodingTools(
            self.args, self.store, grant, workspace, self.catalog, self.approve
        )
        self.workspace = workspace
        self.bash_id = None
        self.live_output = {}
        self.worker_rows = {}
        self.completion_paths = None
        tools.shell.on_event = self.shell_output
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
        self.context_window = None
        self.context_in_task = False
        self.context_stream_bytes: int | None = None
        self.context_dirty = False
        self.prompts = [t["prompt"] for t in conversation.turns]
        self.position = len(self.prompts)
        self.unsent = ""

    def _sync_model(self) -> None:
        """Keep subagents and compaction on the model chosen for this session."""
        self.tools.model_factory = lambda: self.make_model(self.model_id, stream=False)
        self.tools.workers.factory = lambda model, effort: self._make_model(
            model, effort, stream=False
        )
        self.tools.workers.provider = self.provider
        self.tools.workers.notify = self.worker_event
        self.tools.model_id = self.model_id
        self.tools.reasoning_effort = self.reasoning_effort

    @property
    def history(self) -> list[dict]:
        return self.conversation.history

    @property
    def accent_style(self) -> Style:
        return Style(
            color=Color.parse(self.current_theme.primary).rich_color, bold=True
        )

    def compose(self) -> ComposeResult:
        folder = str(self.workspace)
        if self.workspace.is_relative_to(Path.home()):
            folder = str(Path("~") / self.workspace.relative_to(Path.home()))
        with Horizontal(id="bar"):
            yield Static(
                Text.assemble(
                    ("Harness²  ", self.accent_style),
                    (_plain(folder), "dim"),
                ),
                id="name",
            )
            yield Static(id="pin", markup=False)
        yield VerticalScroll(id="chat", can_focus=False)
        yield Static(id="todos", markup=False)
        yield Static(id="choices", markup=False)
        with Horizontal(id="activity-bar"):
            yield Static(id="activity", markup=False)
            yield Static(id="hints", markup=False)
        with Horizontal(id="entry"):
            yield Static("›", id="chevron")
            yield Composer(
                id="prompt",
                highlight_cursor_line=False,
                placeholder="Ask about this codebase · @ files · / commands",
            )
        with Horizontal(id="footer"):
            yield Static(id="model", markup=False)
            yield Static(id="usage", markup=False)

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
        if self.settings.warning:
            self.line(self.settings.warning, "warning message")
        if not self.model_id or not self.args.base_url:
            self.line(
                "Try /demo offline. For live chat, launch with H2_BASE_URL and H2_MODEL set.",
                "warning message",
            )
        elif not self.conversation.count:
            self.line(
                f"{self.settings.key_label('sessions')} resumes a session. "
                f"{self.settings.key_label('new')} starts a new one.",
                "note",
            )

    def restore_chat(self) -> None:
        self.session_label()
        if self.tools.workers.jobs:
            self.line(
                f"Saved workers · /workers to inspect {len(self.tools.workers.jobs)} reports"
            )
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

    def refresh_todos(self) -> None:
        row = self.query_one("#todos", Static)
        progress = self.tools.plan.progress()
        row.display = bool(progress)
        row.update(_plain(progress))

    def refresh_status(self) -> None:
        self.refresh_todos()
        s = self.snapshot
        pin = s["version"] + (" *" if s["spec"] != s["base_spec"] else "")
        if s["frozen"]:
            pin += " · frozen"
        access = "write" if self.args.write else "read only"
        if self.tools.plan.enabled:
            access = "plan · read only"
        if self.args.shell and not self.tools.plan.enabled:
            access += " + shell"
        if self.attachment:
            access += " · image"
        self.query_one("#pin", Static).update(_plain(f"{pin}  ·  {access}"))
        label = self.model_id or "No model configured"
        if self.profile:
            label = f"{self.route_name} · {label}"
        if self.reasoning_effort:
            label += f"  ·  thinking {self.reasoning_effort}"
        self.query_one("#model", Static).update(_plain(label))
        self.refresh_context()
        self._hints()

    def measure_context(self, history: list[dict]) -> ContextUsage:
        data = self.tools.journal.data
        matching_model = data.get("model") in {None, self.model_id}
        tokens = data.get("context_tokens") if matching_model else None
        if self.context_in_task and (prompt := data.get("prompt")):
            history = [
                *history,
                {"role": "user", "content": prompt},
                *self.tools.journal.messages(data),
            ]
        limit = self.snapshot["spec"].get("policy", {}).get("context_messages", 32)
        return ContextUsage(
            self.context_window or configured_context_window(),
            tokens if type(tokens) is int and tokens >= 0 else None,
            conversation_bytes(history[-limit:], self.conversation.summary),
            data.get("usage", {}).get("cost_usd") if matching_model else None,
        )

    def refresh_context(self) -> None:
        history = self.tools.journal.context(
            self.conversation.turns, self.conversation.through
        )
        self.context_usage = self.measure_context(history)
        self.draw_context()

    def draw_context(self, terminal_width: int | None = None) -> None:
        self.context_dirty = False
        available = max(0, (terminal_width or self.size.width) - 4)
        model_space = min(24, max(0, (available - 20) // 2))
        width = available - model_space
        usage = self.context_usage
        if self.context_stream_bytes is not None:
            usage = replace(
                usage, payload_bytes=usage.payload_bytes + self.context_stream_bytes
            )
        content = usage.meter(width, self.current_theme) if self.model_id else Text()
        self.query_one("#usage", Static).update(content)

    def _hints(self) -> None:
        send = self.settings.key_label("submit")
        cancel = self.settings.key_label("interrupt", all_keys=True)
        if self.selector is not None:
            action = "resume" if self.selector.kind == "session" else "confirm"
            hint = f"↑ ↓ select   {send} {action}   {cancel} cancel"
        elif self.approval is not None:
            hint = f"allow + {send} or {send} to deny"
        elif self.file_completion is not None and self.choices:
            hint = f"↑ ↓ select   {self.settings.key_label('complete')} insert path"
        elif self.job:
            hint = f"/steer   {send} queue   {cancel} stop"
        elif self.size.width < 66:
            hint = "/ help"
        else:
            hint = f"{send} send   {self.settings.key_label('newline')} newline   / commands"
        self.query_one("#hints", Static).update(hint)

    def on_resize(self, event: events.Resize) -> None:
        if hasattr(self, "editor"):
            self._hints()
            self.draw_context(event.size.width)

    def line(self, content: str, style: str = "note message") -> Static:
        item = Static(_plain(content), markup=False, classes=style)
        self.chat.mount(item)
        return item

    def tick(self) -> None:
        if self.context_dirty:
            self.draw_context()
        if self.job:
            elapsed = monotonic() - self.started
            dot = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"[int(elapsed * 9) % 10]
            self.query_one("#activity", Static).update(
                f"{dot}  {self.activity}  {elapsed:.0f}s"
            )

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        self.update_choices(event.text_area)

    def on_text_area_selection_changed(self, event: TextArea.SelectionChanged) -> None:
        if self.selector is None and not event.text_area.text.startswith("/"):
            self.update_choices(event.text_area)

    def update_choices(self, editor: TextArea) -> None:
        if not hasattr(self, "menu"):
            return
        value = editor.text
        previous = self.file_completion
        self.file_completion = None
        if self.selector is not None:
            query = value.casefold()
            matches = [
                option
                for option in self.selector.options
                if query in option.casefold()
                or query
                in self.selector.sessions.get(option, {}).get("title", "").casefold()
            ]
        elif value.startswith("/"):
            matches = [c for c in _COMMANDS if c.startswith(value)]
        else:
            matches = []
            if self.approval is None and editor.selection.is_empty:
                row, column = editor.cursor_location
                if reference := file_reference_at(
                    editor.document.get_line(row), column
                ):
                    start, end, query = reference
                    self.file_completion = row, start, end
                    if self.completion_paths is None:
                        self.completion_paths = self.tools.files.completion_files()
                    matches = match_files(self.completion_paths, query)
        if self.file_completion is None:
            self.completion_paths = None
        if self.choices != matches or bool(previous) != bool(self.file_completion):
            self.choices = matches
            self.choice = 0
            self.choose(0)
            self._hints()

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
        accent = self.accent_style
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
                    style=accent if selected else "default",
                )
                rows.append(
                    f"\n  {date} · {row['count']} turns · {command} · {row['version']}",
                    style="dim",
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
                    style=accent if selected else "default",
                )
                rows.append(("  ·  " + note) if note else "", style="dim")
                continue
            if self.file_completion is not None:
                rows.append(
                    ("› " if selected else "  ") + _plain(command),
                    style=accent if selected else "dim",
                )
                continue
            rows.append(
                ("› " if selected else "  ") + command.ljust(12),
                style=accent if selected else "dim",
            )
            rows.append(_COMMANDS[command], style="bold" if selected else "dim")
        rows.no_wrap = True
        rows.overflow = "ellipsis"
        self.menu.update(rows)

    def enter_text(self, value: str) -> None:
        self.editor.load_text(value)
        self.editor.move_cursor(self.editor.document.end)

    def complete(self) -> None:
        if self.selector is not None or not self.choices:
            return
        choice = self.choices[self.choice]
        if self.file_completion is None:
            self.enter_text(choice + " ")
            return
        row, start, end = self.file_completion
        reference = file_reference(choice)
        if reference is None:
            return
        suffix = self.editor.document.get_line(row)[end:]
        if not suffix:
            reference += " "
        self.editor.replace(
            reference, (row, start), (row, end), maintain_selection_offset=False
        )
        if suffix.startswith(" "):
            self.editor.move_cursor((row, start + len(reference) + 1))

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

    def action_toggle_tools(self) -> None:
        self.expand_tools = not self.expand_tools
        for row in self.chat.query(ToolResult):
            row.collapsed = not self.expand_tools

    def tool_row(self, label: str) -> ToolResult:
        row = ToolResult(label, collapsed=not self.expand_tools)
        self.chat.mount(row)
        return row

    def show_tool_results(self) -> None:
        records = self.tools.journal.data.get("tools", [])
        if not records:
            self.line("No tool calls yet.")
            return
        for record in records:
            label = record["call"]["function"]["name"]
            row = self.tool_row(label)
            result = record["result"] or "Outcome unknown"
            row.finish(label, result, ok=None)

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
        sessions = self.tools.plan.include_todo_sessions(
            self.project, self.tools.workers.picker(self.project)
        )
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
        return (
            self.profile["provider"]
            if self.profile
            else os.environ.get("H2_PROVIDER", "chat")
        )

    def switch_provider(self, name):
        if name != "default" and name not in self.profiles:
            raise ValueError("Unknown profile. Use /provider to list named profiles.")
        profile = self.profiles.get(name)
        url = profile["base_url"] if profile else self.initial_url
        model = (
            profile["model"] if profile else self.args.model or os.getenv("H2_MODEL")
        )
        if not url or not model:
            raise ValueError("Configure the profile endpoint and model first.")
        ChatModel(base_url=url, model=model, **auth(profile))
        if name != self.route_name or model != self.model_id:
            self.tools.journal.reset_context()
            self.context_window = None
        self.args.base_url = url
        self.profile, self.route_name = profile, name
        self.reasoning_effort = self.backup = None
        self.model_id = model
        self._sync_model()
        self.refresh_status()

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
        if model_id != self.model_id:
            self.tools.journal.reset_context()
            self.context_window = None
        self.model_id = model_id
        self.reasoning_effort = effort
        self._sync_model()
        if self.backup == model_id:
            self.backup = None
        if not self.profile:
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
                **(
                    auth(self.profile)
                    if self.profile
                    else dict(auth(None), provider=self.provider)
                ),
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
                if prompt == "allow":
                    self.approval.set_result(True)
                elif self.scoped_prompt and prompt in {"session", "project"}:
                    self.approval.set_result(prompt)
                else:
                    self.approval.set_result(False)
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
            name, _, value = prompt.partition(" ")
            if name in {"/todo", "/tasks"} and value.strip() in {"", "list"}:
                self.line(self.tools.plan.render())
                self.enter_text("")
                return
            if name in worker_commands.LIVE:
                try:
                    worker_commands.live(self, name, value.strip())
                except ValueError as error:
                    self.line(str(error), "error message")
                self.enter_text("")
                return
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
        # TextArea change notifications can trail a pasted command and Enter.
        # Complete only a partial name using the current editor contents.
        if prompt.startswith("/") and " " not in prompt and prompt not in _COMMANDS:
            self.update_choices(self.editor)
            if self.choices:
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

    def show_diff(self, diff):
        self.chat.mount(
            Static(
                Syntax(
                    _plain(diff), "diff", word_wrap=True, background_color="default"
                ),
                classes="message",
            )
        )

    async def approve(self, name, args):
        if name == "merge_worker":
            args = dict(args)
            self.show_diff(args.pop("diff"))
        previous = self.editor.text
        self.enter_text("")
        self.activity = "Awaiting approval"
        self.scoped_prompt = self.tools.rememberable(name)
        choices = "Type allow for one use"
        if self.scoped_prompt:
            choices += ", session for this exact action in this session"
            if self.tools.policy.project_available:
                choices += ", or project for this checkout"
        self.approval = asyncio.get_running_loop().create_future()
        self.line(
            f"Allow {name}?\n"
            + json.dumps(args, ensure_ascii=True)
            + "\n"
            + choices
            + f". {self.settings.key_label('submit')} denies.",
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

    async def switch_session(self, options, grant=None):
        old_workers = self.tools.workers
        old_shell = self.tools.shell
        self.session_routes[self.snapshot["session_id"]] = (
            self.route_name,
            self.model_id,
            self.reasoning_effort,
            self.backup,
        )
        self._bind(options, grant)
        if options.resume:
            route = self.session_routes.get(options.resume)
            if route:
                self.route_name, self.model_id, self.reasoning_effort, self.backup = (
                    route
                )
                self.profile = self.profiles.get(self.route_name)
                self.args.base_url = (
                    self.profile["base_url"] if self.profile else self.initial_url
                )
            else:
                self.profile = None
                self.route_name = "default"
                self.args.base_url = self.initial_url
                self.backup = None
                self.model_id, self.reasoning_effort = model_selection(
                    options, self.store, self.snapshot
                )
        else:
            self.backup = None
        self._sync_model()
        old_workers.notify = None
        await old_workers.close()
        old_shell.on_event = None
        await old_shell.close()
        self.query_one("#name", Static).update(
            Text("Harness²  " + _plain(str(self.workspace)))
        )
        await self.chat.remove_children()
        self.restore_chat()
        self.refresh_status()

    async def branch(self, name, *, frozen=False, through=None, options=None):
        if self.tools.gate.pending:
            raise ValueError("Resolve pending checks before forking this session.")
        grant = fork_session(
            self.store, self.tools.journal, name, frozen=frozen, through=through
        )
        if options is None:
            options = argparse.Namespace(**vars(self.args))
            options.worktree = self.workspace != self.root_workspace or options.worktree
        options.resume = None
        await self.switch_session(options, grant)

    def worker_event(self, job):
        key = job["id"]
        if key not in self.worker_rows:
            self.worker_rows[key] = self.line("")
        self.worker_rows[key].update(Text(_plain(worker_label(job))))

    def shell_output(self, event):
        key = event["id"]
        if key not in self.live_output:
            self.live_output[key] = (self.line("", "note message"), "")
        row, tail = self.live_output[key]
        tail = (tail + _plain(event["output"]))[-8192:]
        self.live_output[key] = (row, tail)
        row.update(Text(f"Shell {key}\n" + tail))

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
        for rows in self.tool_rows.values():
            for row in rows:
                row.finish("Tool interrupted", "Outcome unknown", ok=False)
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
        self.tools.workers.notify = None
        await self.tools.workers.close()
        self.tools.shell.on_event = None
        await self.tools.shell.close()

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
        window = getattr(model, "context_window", None)
        self.context_window = window if type(window) is int and window > 0 else None
        if self.args.auto_compact and self.conversation.needs_compaction(
            self.snapshot["spec"], self.tools.journal, model
        ):
            await self.compact("")
        self.line(prompt, "message user")
        try:
            self._sync_model()
            image, self.attachment = self.attachment, None
            self.context_in_task = True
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
            self.context_in_task = False
            self.context_stream_bytes = None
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
        self.tools.journal.reset_context()
        self.refresh_context()
        self.line(
            f"Summarized through turn {self.conversation.through}  ·  /summary to review",
            "success message",
        )

    def make_model(self, model_id: str, *, stream: bool = True) -> ChatModel:
        primary = self._make_model(model_id, self.reasoning_effort, stream=stream)
        if not self.backup or self.backup == model_id:
            return primary
        backup = self.backup
        return Fallback(
            primary,
            self._make_model(backup, None, stream=stream),
            lambda: self.line(
                f"Switched to fallback {backup} for this task.", "warning message"
            ),
        )

    def _make_model(
        self, model_id: str, effort: str | None, *, stream: bool = True
    ) -> ChatModel:
        return ChatModel(
            base_url=self.args.base_url,
            model=model_id,
            **auth(self.profile),
            reasoning_effort=effort,
            on_delta=self.delta if stream and not self.args.no_stream else None,
        )

    async def delta(self, chunk: str) -> None:
        if self.preview is None:
            self.preview = self.line("", "preview message")
        self.activity = "Drafting · unverified"
        chunk = _plain(chunk)
        self.partial += chunk
        self.preview.update(self.partial)
        if self.context_stream_bytes is not None:
            self.context_stream_bytes += len(json.dumps(chunk)) - 2
            self.context_dirty = True

    def drop_preview(self) -> None:
        if self.preview is not None:
            self.preview.remove()
            self.preview = None
            self.partial = ""

    async def report(self, event: dict) -> None:
        kind = event["type"]
        if kind == "request":
            self.drop_preview()
            self.activity = f"Thinking · turn {event['turn']}"
            self.tools.journal.reset_context()
            self.context_stream_bytes = 0
            self.refresh_context()
        elif kind == "usage":
            self.context_stream_bytes = None
            self.refresh_status()
        elif kind == "tool":
            self.drop_preview()
            self.activity = event["name"]
            if event["name"] in {"todo", "update_plan"}:
                return
            key = event.get("call_id") or (event["name"], event.get("path"))
            label = (event["name"] + "  " + event.get("path", "")).rstrip()
            self.tool_rows.setdefault(key, []).append(self.tool_row(label))
        elif kind == "tool_result":
            ok = event["ok"]
            label = event.get("summary") or event["name"]
            if path := event.get("path"):
                label += "  " + path
            if error := event.get("error"):
                label += "  ·  " + error
            if ok and event["name"] in {"todo", "update_plan"}:
                self.refresh_todos()
                plan = self.tools.plan
                label = f"Todos  {plan.completed}/{len(plan.items)} done"
                last = self.chat.children[-1] if self.chat.children else None
                if isinstance(last, ToolResult) and last.has_class("todo-list"):
                    row = last
                else:
                    row = self.tool_row(label)
                    row.add_class("todo-list")
                row.finish(label, plan.render(), ok=True)
                return
            if ok and event["name"] in {"propose_patch", "revert"}:
                label += "  ·  /diff to review"
            key = event.get("call_id") or (event["name"], event.get("path"))
            pending_rows = self.tool_rows.get(key, [])
            row = pending_rows.pop(0) if pending_rows else self.tool_row(label)
            row.finish(label, event.get("result"), ok=ok)
        elif kind == "steering":
            self.drop_preview()
        elif kind == "diagnostics":
            for item in event["items"]:
                label = item["check"] + " output"
                self.tool_row(label).finish(label, item["output"][-4096:], ok=None)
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
        for item in event.get("receipts", []) if kind != "tool_result" else ():
            self.line(
                ("✓ " if item["ok"] else "× ") + item["name"],
                "success" if item["ok"] else "error",
            )

    async def command(self, name: str, value: str) -> None:
        if name in COMMANDS:
            return await run_command(self, name, value)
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
                    self.show_diff(diff)
                else:
                    self.line("No tracked changes.")
            case "/rename":
                self.store.rename_chat(
                    s["session_id"], self.conversation.generation, value
                )
                self.line("Renamed conversation to " + value)
            case "/context":
                data = self.tools.journal.data
                history = self.tools.journal.context(
                    self.conversation.turns, self.conversation.through
                )
                usage_view = self.measure_context(history)
                details = usage_view.detail()
                details.append(
                    f"History  {len(history)} messages · {self.conversation.through} summarized turns"
                )
                if usage := data.get("usage"):
                    counts = [
                        f"{usage[key]:,} {label}"
                        for key, label in (
                            ("prompt_tokens", "input"),
                            ("completion_tokens", "output"),
                            ("total_tokens", "total"),
                        )
                        if key in usage
                    ]
                    if "cost_usd" in usage:
                        counts.append(f"${usage['cost_usd']:.6f}")
                    if counts:
                        details.append("Latest task  " + " · ".join(counts))
                if (
                    usage_view.percentage >= 70
                    and self.conversation.count - self.conversation.through > 1
                ):
                    details.append(
                        "Use /compact to summarize earlier turns and free up context."
                    )
                if failures := data.get("failures"):
                    details.append("Failed checks  " + json.dumps(failures))
                self.line("\n".join(details))
            case "/image":
                self.attachment = attach(value) if value else None
                self.line(
                    "Image attached for next prompt."
                    if value
                    else "Attachment cleared."
                )
            case "/tools":
                self.show_tool_results()
            case "/retry" | "/recover":
                j = self.tools.journal
                prompt = j.data.get("prompt")
                if not prompt or (name == "/recover" and not j.interrupted):
                    raise ValueError("No matching task to continue.")
                await self.run_prompt(prompt, recover=name == "/recover")
            case "/help":
                self.line(
                    "\n".join(f"{cmd:12}{desc}" for cmd, desc in _COMMANDS.items())
                    + "\n\n"
                    + self.settings.help_shortcuts()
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
                if self.tools.shell.active or self.tools.workers.running:
                    raise ValueError("Stop running jobs before clearing.")
                await clear_session(self.store, self.tools.journal, self.tools.files)
                self.conversation.reload()
                self.tools.plan.save([], enabled=False)
                self.tools.workers.clear()
                self.worker_rows.clear()
                self.live_output.clear()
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
                if name == "/new" and (
                    value == "--worktree" or value.startswith("--worktree ")
                ):
                    options.worktree = True
                    value = value[len("--worktree") :].strip()
                options.clean = name == "/clean"
                options.version = value if name == "/new" and value else None
                options.resume = value if name == "/resume" else None
                if options.resume:
                    options.frozen = False
                    options.learning_budget = None
                if name == "/new" and value.startswith("--session "):
                    options.session = value.removeprefix("--session ").strip()
                    options.version = None
                await self.switch_session(options)
