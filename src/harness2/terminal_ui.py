"""Settings, context meter, file completion and clipboard support."""

import asyncio
import json
import os
import re
import shutil
import sys
import tomllib
from dataclasses import dataclass
from heapq import nsmallest
from pathlib import Path

from rich.text import Text
from textual.binding import Binding
from textual.theme import BUILTIN_THEMES, Theme

from .coding import MAX_IMAGE_BYTES
from .runtime import MAX_CONTEXT_BYTES

HARNESS_THEME = Theme(
    name="harness-dark",
    primary="#74d8c1",
    accent="#74d8c1",
    foreground="#e2e6eb",
    background="#16191e",
    surface="#20262f",
    panel="#202a31",
    warning="#f4be74",
    error="#ff928c",
    success="#74d8c1",
)

SHORTCUTS = {
    "submit": ("enter", "Send"),
    "newline": ("ctrl+j,shift+enter,alt+enter", "New line"),
    "complete": ("tab", "Complete"),
    "interrupt": ("ctrl+c,escape", "Cancel"),
    "close": ("ctrl+d", "Exit"),
    "sessions": ("ctrl+r", "Resume"),
    "new": ("ctrl+n", "New session"),
    "page_up": ("pageup", "Scroll up"),
    "page_down": ("pagedown", "Scroll down"),
    "latest": ("ctrl+end", "Latest output"),
    "toggle_tools": ("ctrl+o", "Toggle tool results"),
    "paste_image": ("ctrl+v", "Paste clipboard image"),
}
_KEY = re.compile(r"(?:(?:ctrl|alt|shift|meta|super)\+)*[a-z0-9_]+")
_REFERENCE = re.compile(r"""(?<![\w@])@(?:"[^"]*"?|'[^']*'?|[^\s`"'<>()[\]{}]*)""")
_BARE_PATH = re.compile(r"""[^\s`"'<>()[\]{}]+""")
_PUNCTUATION = ".,:;!?"


def shortcut(name: str, action: str | None = None) -> Binding:
    keys, description = SHORTCUTS[name]
    return Binding(keys, action or name, description, priority=True, id=name)


@dataclass
class TerminalSettings:
    theme: str
    shortcuts: dict[str, str]
    warning: str = ""

    @classmethod
    def load(cls) -> "TerminalSettings":
        directory = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")
        path = directory / "harness2" / "tui.toml"
        try:
            with path.open("rb") as stream:
                raw = stream.read(16_385)
            if len(raw) > 16_384:
                raise ValueError("settings exceed 16 KiB")
            settings = tomllib.loads(raw.decode("utf-8"))
            theme = settings.get("theme", HARNESS_THEME.name)
            if not isinstance(theme, str) or theme not in (
                HARNESS_THEME.name,
                *BUILTIN_THEMES,
            ):
                raise ValueError("unknown theme")
            overrides = settings.get("shortcuts", {})
            if not isinstance(overrides, dict) or overrides.keys() - SHORTCUTS.keys():
                raise ValueError("unknown shortcut action")
            keymap = {}
            for name, value in overrides.items():
                keys = value.casefold().split(",") if isinstance(value, str) else []
                keys = [key.strip() for key in keys]
                if not keys or any(not _KEY.fullmatch(key) for key in keys):
                    raise ValueError(f"invalid shortcut for {name}")
                keymap[name] = ",".join(keys)
            effective = [
                key
                for name, (default, _) in SHORTCUTS.items()
                for key in keymap.get(name, default).split(",")
            ]
            if len(effective) != len(set(effective)):
                raise ValueError("multiple shortcuts use the same key")
        except FileNotFoundError:
            return cls(HARNESS_THEME.name, {})
        except (OSError, ValueError) as error:
            return cls(HARNESS_THEME.name, {}, f"Could not load {path} ({error}).")
        return cls(theme, keymap)

    def keys(self, name: str) -> list[str]:
        return self.shortcuts.get(name, SHORTCUTS[name][0]).split(",")

    def key_label(self, name: str, *, all_keys: bool = False) -> str:
        labels = (key.title() for key in self.keys(name))
        return "/".join(labels) if all_keys else next(labels)

    def help_shortcuts(self) -> str:
        return "↑ ↓  History or selection\n" + "\n".join(
            f"{self.key_label(name, all_keys=True)}  {description}"
            for name, (_, description) in SHORTCUTS.items()
        )


def file_reference_at(line: str, column: int) -> tuple[int, int, str] | None:
    """Find an incomplete @path around the cursor, including its replace range."""
    for match in _REFERENCE.finditer(line):
        if not match.start() < column <= match.end():
            continue
        start, end = match.span()
        query = line[start + 1 : column]
        if query.startswith(("'", '"')):
            quote = query[0]
            query = query[1:]
            if quote in query:
                continue
        else:
            end = start + len(match.group().rstrip(_PUNCTUATION))
            query = line[start + 1 : min(column, end)]
        return start, end, query.removeprefix("./")
    return None


def file_reference(path: str) -> str | None:
    if _BARE_PATH.fullmatch(path) and path[-1] not in _PUNCTUATION:
        return "@" + path
    for quote in ('"', "'"):
        if quote not in path:
            return f"@{quote}{path}{quote}"
    return None


def _path_score(path: str, query: str) -> tuple[int, int, int] | None:
    basename = path.rsplit("/", 1)[-1]
    if basename == query or path == query:
        return 0, 0, len(path)
    if basename.startswith(query) or path.startswith(query):
        return 1, 0, len(path)
    if query in path:
        return 2, path.index(query), len(path)
    start = path.find(query[0])
    end = start
    for character in query[1:]:
        if end < 0:
            return None
        end = path.find(character, end + 1)
    if end < 0:
        return None
    return 3, end - start - len(query) + 1, len(path)


def match_files(paths: list[str], query: str) -> list[str]:
    needle = query.casefold()
    scores = (
        (score, path)
        for path in paths
        if file_reference(path) is not None
        if (score := _path_score(path.casefold(), needle)) is not None
    )
    return [path for _, path in nsmallest(40, scores)]


def configured_context_window() -> int | None:
    try:
        window = int(os.getenv("H2_CONTEXT_WINDOW", "0"))
    except ValueError:
        return None
    return window if 1 <= window <= 1_000_000_000 else None


def conversation_bytes(messages: list[dict], summary: str) -> int:
    """Approximate request bytes from the conversation material we can see."""
    if summary:
        messages = [{"role": "assistant", "content": summary}, *messages]
    return len(json.dumps(messages, separators=(",", ":"))) if messages else 0


@dataclass(frozen=True)
class ContextUsage:
    window: int | None
    reported_tokens: int | None
    payload_bytes: int
    cost_usd: float | None = None

    @property
    def tokens(self) -> int:
        if self.reported_tokens is not None:
            return self.reported_tokens
        return (self.payload_bytes + 3) // 4

    @property
    def occupancy(self) -> tuple[int, int]:
        return (
            (self.tokens, self.window)
            if self.window is not None
            else (self.payload_bytes, MAX_CONTEXT_BYTES)
        )

    @property
    def percentage(self) -> int:
        used, capacity = self.occupancy
        return 100 * used // capacity

    def detail(self) -> list[str]:
        source = (
            "latest provider request"
            if self.reported_tokens is not None
            else "estimate from conversation bytes"
        )
        lines = [f"Input tokens  {self.tokens:,} ({source})"]
        if self.window is None:
            lines.extend(
                [
                    "Model window  unspecified (set H2_CONTEXT_WINDOW)",
                    f"Harness payload estimate  {self.payload_bytes:,}/{MAX_CONTEXT_BYTES:,} bytes ({self.percentage}%)",
                ]
            )
        else:
            remaining = max(0, self.window - self.tokens)
            lines.append(
                f"Model window  {self.window:,} tokens · {self.percentage}% used · {remaining:,} free"
            )
        return lines

    def meter(self, width: int, theme: Theme) -> Text:
        """Render one line, preserving the percentage and segments as space shrinks."""
        percent = f"{self.percentage:,}%"
        if self.window is not None:
            estimate = "~" if self.reported_tokens is None else ""
            label = f"Ctx {estimate}{self.tokens:,}/{self.window:,} ({percent})"
            short = f"Ctx {estimate}{percent}"
        else:
            estimate = "~" if self.reported_tokens is None else ""
            label = f"Payload ~{percent}  ·  {estimate}{self.tokens:,} tok"
            short = f"Payload ~{percent}"

        minimum_meter_width = 6  # room for four segments and their separator
        if len(label) + minimum_meter_width > width:
            label = short
        if len(label) > width:
            clipped = Text(label, no_wrap=True, overflow="ellipsis")
            clipped.truncate(width)
            return clipped

        cost = ""
        if self.cost_usd is not None:
            amount = self.cost_usd
            cost = (
                f"  ·  ${amount:.4f} task"
                if amount == 0 or amount >= 0.0001
                else f"  ·  ${amount:.2g} task"
            )
            if len(label) + len(cost) + minimum_meter_width > width:
                cost = ""

        cells = min(12, width - len(label) - len(cost) - 2)
        meter = Text(no_wrap=True, overflow="ellipsis")
        if cells >= 4:
            used, capacity = self.occupancy
            filled = (used * cells + capacity // 2) // capacity
            filled = (
                min(cells - 1, max(1, filled))
                if 0 < used < capacity
                else min(cells, filled)
            )
            color = (
                theme.error
                if self.percentage >= 90
                else theme.warning
                if self.percentage >= 70
                else theme.primary
            )
            meter.append("▰" * filled, style=color)
            meter.append("▱" * (cells - filled), style="dim")
            meter.append("  ")
        meter.append(label + cost)
        return meter


def _clipboard_commands():
    if sys.platform == "darwin" and shutil.which("pngpaste"):
        yield ["pngpaste", "-"]
    for mime in ("image/png", "image/jpeg"):
        if os.getenv("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
            yield ["wl-paste", "--no-newline", "--type", mime]
        if os.getenv("DISPLAY") and shutil.which("xclip"):
            yield ["xclip", "-selection", "clipboard", "-target", mime, "-out"]


async def clipboard_image() -> bytes | None:
    """Read a PNG or JPEG only when the operator invokes the paste shortcut."""
    try:
        async with asyncio.timeout(2):
            for command in _clipboard_commands():
                try:
                    child = await asyncio.create_subprocess_exec(
                        *command,
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                except OSError:
                    continue
                try:
                    try:
                        await child.stdout.readexactly(MAX_IMAGE_BYTES + 1)
                    except asyncio.IncompleteReadError as error:
                        if await child.wait() == 0 and error.partial:
                            return error.partial
                    else:
                        raise ValueError("Attach a PNG or JPEG up to 4 MiB.")
                finally:
                    if child.returncode is None:
                        try:
                            child.kill()
                        except ProcessLookupError:
                            pass
                        await child.communicate()
    except TimeoutError:
        return None
    return None
