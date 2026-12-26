"""Bounded workspace operations and session tools for the standalone harness."""

import asyncio
import json
import os
import re
import secrets
import stat
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Event, RLock
from typing import Any

from . import engine
from .workspace_git import Git
from .workspace_history import (
    Change,
    Checkpoint,
    Entry,
    History,
    WorkspaceHistory,
    cumulative_diff,
    reverse,
    text_diff,
)

MAX_FILE_BYTES = 1024 * 1024
MAX_READ_BYTES = 24_000
MAX_DIRECTORY_ENTRIES = 200
MAX_DIRECTORY_SCAN = 4096
MAX_READ_LINES = 500
MAX_INSTRUCTION_BYTES = 64 * 1024
MAX_EDIT_FILES = 8
MAX_SEARCH_BYTES = 8 * MAX_FILE_BYTES
_TOOL_OUTPUT_BUDGET = 10_000
_REFERENCE = re.compile(
    r"""(?<![\w@])@(?:"([^"\n]+)"|'([^'\n]+)'|([^\s`"'<>()[\]{}]+))"""
)
_DIGEST = re.compile(r"[0-9a-f]{64}")
_IGNORED_DIRECTORIES = frozenset(
    {
        ".cache",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        "node_modules",
        "venv",
    }
)
_BLOCKED_NAMES = frozenset(
    {
        ".aws",
        ".codex",
        ".docker",
        ".env",
        ".git",
        ".gitconfig",
        ".gnupg",
        ".h2",
        ".kube",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".ssh",
    }
)
_DIRECTORY_FLAGS = (
    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
)
_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)

_PATH = {"type": "string", "description": "Normalized workspace-relative POSIX path."}
_ROOT_PATH = _PATH | {"default": "."}
_LIMIT = {
    "type": "integer",
    "minimum": 1,
    "maximum": MAX_DIRECTORY_ENTRIES,
    "default": 100,
}
_EXPECTED_DIGEST = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
_EDIT_FIELDS = {
    "path": _PATH,
    "expected_digest": _EXPECTED_DIGEST,
    "old": {"type": "string", "minLength": 1},
    "new": {"type": "string"},
}

# Each entry supplies an OpenAI-compatible description, properties and required fields.
FILE_TOOLS = {
    "list_files": (
        "List immediate workspace files and directories. Use '.' for the root.",
        {"path": _ROOT_PATH, "limit": _LIMIT},
        [],
    ),
    "find_files": (
        "Find workspace files recursively by glob. A bare glob like '*.py' matches at any depth.",
        {
            "path": _ROOT_PATH,
            "pattern": {"type": "string", "default": "**"},
            "limit": _LIMIT,
        },
        [],
    ),
    "grep": (
        "Search UTF-8 workspace files recursively for literal text and return matching lines.",
        {
            "query": {"type": "string", "minLength": 1, "maxLength": 512},
            "path": _ROOT_PATH,
            "pattern": {"type": "string", "default": "**"},
            "ignore_case": {"type": "boolean", "default": False},
            "limit": _LIMIT,
        },
        ["query"],
    ),
    "git_status": (
        "Show staged, unstaged and untracked paths in the workspace.",
        {"path": _ROOT_PATH},
        [],
    ),
    "git_diff": (
        "Show a bounded text diff of unstaged or staged Git changes in the workspace.",
        {"path": _ROOT_PATH, "staged": {"type": "boolean", "default": False}},
        [],
    ),
    "git_log": (
        "Show recent Git commit hashes and subjects for the workspace.",
        {
            "path": _ROOT_PATH,
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
        },
        [],
    ),
    "read_file": (
        "Read a bounded range of numbered lines from a UTF-8 workspace file and return its digest.",
        {
            "path": _PATH,
            "start_line": {"type": "integer", "minimum": 1, "default": 1},
            "max_lines": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_READ_LINES,
                "default": 200,
            },
        },
        ["path"],
    ),
    "edit_file": (
        "Replace exactly one occurrence of old with new. Use the current digest from read_file.",
        _EDIT_FIELDS,
        list(_EDIT_FIELDS),
    ),
    "edit_files": (
        "Apply one exact replacement to each of several files as a single transaction.",
        {
            "edits": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_EDIT_FILES,
                "items": {
                    "type": "object",
                    "properties": _EDIT_FIELDS,
                    "required": list(_EDIT_FIELDS),
                    "additionalProperties": False,
                },
            }
        },
        ["edits"],
    ),
    "create_file": (
        "Create a UTF-8 file inside an existing workspace directory. The path must be unused.",
        {"path": _PATH, "content": {"type": "string"}},
        ["path", "content"],
    ),
    "move_file": (
        "Move a UTF-8 file into an existing workspace directory without overwriting the destination.",
        {"path": _PATH, "destination": _PATH, "expected_digest": _EXPECTED_DIGEST},
        ["path", "destination", "expected_digest"],
    ),
    "delete_file": (
        "Delete a UTF-8 workspace file using the current digest from read_file.",
        {"path": _PATH, "expected_digest": _EXPECTED_DIGEST},
        ["path", "expected_digest"],
    ),
    "mkdir": (
        "Create a workspace directory inside an existing directory.",
        {"path": _PATH},
        ["path"],
    ),
}
_SESSION_TOOLS = {
    "inspect": (
        "Inspect pinned version, allowed checks, current rules and policy, and the current digest.",
        {},
        [],
    ),
    "propose_patch": (
        (
            "Update the private adaptive draft. The patch object needs \"schema\": 1 and "
            "\"base\" set to the current digest string returned by inspect (no other key "
            "replaces it). Include add_rules, policy, or both. Policy accepts guidance, "
            "context_messages (4 to 60), and planning ('direct' or 'plan_first'). Each added "
            "rule has id, when with changed_paths, before='finish', actions listing approved "
            "{'check': ID} entries, and on_failure with return_to='repair', max_retries 0 or 1, "
            "and exhausted='report_blocked'."
        ),
        {"patch": {"type": "object"}},
        ["patch"],
    ),
    "revert": (
        "Undo the latest draft patch using the current digest.",
        {"expected_digest": _EXPECTED_DIGEST},
        ["expected_digest"],
    ),
    "run_checks": (
        "Run the applicable operator-approved checks for the current workspace and rules.",
        {},
        [],
    ),
}
_WRITES = frozenset(
    {"edit_file", "edit_files", "create_file", "move_file", "delete_file", "mkdir"}
)
_SNAPSHOT_FIELDS = (
    "session_id",
    "project",
    "mode",
    "version",
    "frozen",
    "allowed_checks",
    "base_spec",
    "spec",
    "digest",
    "draft_sequence",
    "accepted_patches",
    "learning_budget",
    "learning_usage",
)


def _component_allowed(component: str) -> bool:
    folded = component.casefold()
    return (
        component not in {"", ".", ".."}
        and folded not in _BLOCKED_NAMES
        and not folded.startswith((".env.", ".h2-"))
        and not any(char in "\\:" or not char.isprintable() for char in component)
    )


def path_parts(path: object) -> list[str]:
    if not isinstance(path, str) or len(path) > engine.MAX_PATH_LENGTH:
        raise ValueError("invalid workspace-relative path")
    parts = path.split("/")
    if len(parts) > 64 or any(not _component_allowed(part) for part in parts):
        raise ValueError("invalid or protected workspace path")
    return parts


def _integer(value: object, label: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be an integer from {minimum} to {maximum}")
    return value


def _text_bytes(value: object) -> bytes:
    if not isinstance(value, str) or len(value) > MAX_FILE_BYTES or "\0" in value:
        raise ValueError("file content must be UTF-8 text of at most 1 MiB")
    try:
        data = value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("file content must be valid UTF-8 text") from None
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("file content exceeds 1 MiB")
    return data


def _check_digest(value: object) -> None:
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise ValueError("expected_digest must be a lowercase SHA-256 hex digest")


def _regular(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _file_state(info: os.stat_result) -> tuple:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _read_data(directory: int, name: str) -> tuple[bytes, os.stat_result]:
    current = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if not _regular(current):
        raise ValueError("workspace file must be a regular file with a single link")
    with os.fdopen(os.open(name, _READ_FLAGS, dir_fd=directory), "rb") as stream:
        before = os.fstat(stream.fileno())
        if not _regular(before) or _file_state(current) != _file_state(before):
            raise ValueError("workspace file changed while opening it")
        if before.st_size > MAX_FILE_BYTES:
            raise ValueError("workspace file exceeds 1 MiB")
        raw = stream.read(MAX_FILE_BYTES + 1)
        after = os.fstat(stream.fileno())
    if _file_state(before) != _file_state(after):
        raise ValueError("workspace file changed while reading it")
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError("workspace file exceeds 1 MiB")
    return raw, after


def _decode(raw: bytes) -> str:
    if b"\0" in raw:
        raise ValueError("workspace file must contain UTF-8 text")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("workspace file must contain UTF-8 text") from None


@contextmanager
def _temporary_file(directory: int, data: bytes, mode: int) -> Iterator[str]:
    name = f".h2-edit-{secrets.token_hex(16)}"
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            os.fchmod(stream.fileno(), mode)
        yield name
    finally:
        try:
            os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            pass


@dataclass
class _Scan:
    remaining: int = MAX_DIRECTORY_SCAN
    truncated: bool = False


def _pattern_parts(pattern: object) -> list[str]:
    if (
        not isinstance(pattern, str)
        or not pattern
        or len(pattern) > 512
        or any(not char.isprintable() or char in "\\:" for char in pattern)
    ):
        raise ValueError("invalid file glob")
    parts = pattern.split("/")
    if len(parts) > 64 or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("invalid file glob")
    return ["**", *parts] if len(parts) == 1 else parts


def _text_output(text: str, truncated: bool) -> dict:
    if len(json.dumps(text)) <= _TOOL_OUTPUT_BUDGET:
        return {"output": text, "truncated": truncated}
    low, high = 0, len(text)
    while high - low > 1:
        middle = (low + high) // 2
        if len(json.dumps(text[:middle])) <= _TOOL_OUTPUT_BUDGET:
            low = middle
        else:
            high = middle
    return {"output": text[:low], "truncated": True}


@dataclass(frozen=True)
class _FileTurn:
    seq: int


@dataclass(frozen=True)
class _ChangeState:
    parent: tuple[int, int]
    entry: tuple | None


class WorkspaceTools:
    """Use a fixed catalog and session binding for one workspace."""

    def __init__(
        self,
        *,
        workspace: Path,
        catalog: dict[str, list[str]],
        session: Any,
        allow_write: bool = False,
        files: bool = True,
        checkpoint_dir: Path | None = None,
        write_guard: Callable[[], AbstractContextManager] = nullcontext,
    ) -> None:
        if files and (os.name != "posix" or not hasattr(os, "O_NOFOLLOW")):
            raise ValueError(
                "standalone file tools require POSIX directory descriptors"
            )
        self._workspace = engine.workspace_directory(workspace)
        engine.validate_catalog(catalog)
        self._catalog = deepcopy(catalog)
        self._session = session
        self._files = files
        self._allow_write = files and allow_write
        self._history = WorkspaceHistory(
            self._workspace, checkpoint_dir if files else None
        )
        self._write_guard = write_guard
        self._turn: _FileTurn | None = None
        self._tool_specs = dict(_SESSION_TOOLS)
        if files:
            self._tool_specs.update(
                {
                    name: spec
                    for name, spec in FILE_TOOLS.items()
                    if allow_write or name not in _WRITES
                }
            )
        self._lock = RLock()
        self._edited_paths: set[str] = set()

    @property
    def checks_enabled(self) -> bool:
        return bool(self._catalog)

    def schemas(self) -> list[dict]:
        return [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": {
                        "type": "object",
                        "properties": deepcopy(properties),
                        "required": list(required),
                        "additionalProperties": False,
                    },
                },
            }
            for name, (description, properties, required) in self._tool_specs.items()
        ]

    async def call(self, name: str, arguments: dict) -> dict:
        if not isinstance(name, str) or name not in self._tool_specs:
            raise ValueError("tool is unavailable in this session")
        _, properties, required = self._tool_specs[name]
        if (
            not isinstance(arguments, dict)
            or not set(required) <= arguments.keys() <= properties.keys()
        ):
            raise ValueError("invalid tool argument fields")
        if name == "run_checks":
            cancelled = Event()
            try:
                return await asyncio.to_thread(self._run_checks, cancelled)
            finally:
                cancelled.set()
        return await asyncio.to_thread(self._dispatch, name, arguments, self._turn)

    async def snapshot(self) -> dict:
        return await asyncio.to_thread(self._snapshot, self._session.inspect)

    async def verify(self) -> list[dict]:
        return (await self.call("run_checks", {}))["receipts"]

    async def changes(self) -> str:
        return await asyncio.to_thread(self._changes)

    async def undo(self) -> str:
        if not self._allow_write:
            raise ValueError("workspace writes are disabled")
        return await asyncio.to_thread(self._undo)

    def begin_turn(self, seq: int) -> None:
        with self._lock:
            if self._turn is not None:
                raise ValueError("a workspace turn is already active")
            self._turn = _FileTurn(seq)

    def end_turn(self) -> None:
        with self._lock:
            self._turn = None

    @property
    def workspace(self) -> Path:
        return self._workspace

    async def instructions(self, prompt: str) -> str:
        if not self._files:
            return ""
        return await asyncio.to_thread(self._instructions, prompt)

    def completion_files(self) -> list[str]:
        """Paths for operator completion, using the same bounds as file tools."""
        if not self._files:
            return []
        try:
            return ["/".join(parts) for parts in self._walk([], _Scan())]
        except OSError:
            return []

    def _snapshot(self, operation, *args) -> dict:
        snapshot = operation(*args)
        allowed = snapshot.get("allowed_checks")
        if not isinstance(allowed, list) or sorted(self._catalog) != sorted(allowed):
            raise ValueError(
                "workspace catalog does not match the session's authorized checks"
            )
        spec = snapshot.get("spec")
        engine.validate_spec(spec, set(self._catalog))
        if snapshot.get("digest") != engine.digest(spec):
            raise ValueError("session draft digest mismatch")
        return deepcopy(
            {key: snapshot[key] for key in _SNAPSHOT_FIELDS if key in snapshot}
        )

    def _dispatch(
        self, name: str, arguments: dict, turn: "_FileTurn | None" = None
    ) -> dict:
        if name == "inspect":
            return self._snapshot(self._session.inspect)
        if name == "propose_patch":
            return self._snapshot(self._session.propose, arguments["patch"])
        if name == "revert":
            _check_digest(arguments["expected_digest"])
            return self._snapshot(self._session.revert, arguments["expected_digest"])
        try:
            operation = getattr(self, f"_{name}")
            if name not in _WRITES:
                return operation(**arguments)
            with self._lock:
                if turn is not self._turn:
                    raise ValueError("workspace turn changed before the file write")
                return operation(**arguments)
        except FileExistsError:
            raise ValueError("workspace file already exists") from None
        except FileNotFoundError:
            raise ValueError("workspace path does not exist") from None
        except OSError:
            raise ValueError(
                "workspace path is inaccessible or has an unsupported type"
            ) from None

    @contextmanager
    def _directory(self, parts: list[str]) -> Iterator[int]:
        resolved = self._resolve_directory(parts)
        directory = os.open(self._workspace, _DIRECTORY_FLAGS)
        try:
            for part in resolved:
                child = os.open(part, _DIRECTORY_FLAGS, dir_fd=directory)
                os.close(directory)
                directory = child
            yield directory
        finally:
            os.close(directory)

    def _resolve_directory(self, parts: list[str]) -> list[str]:
        """Resolve in-workspace directory symlinks without escaping the workspace."""
        pending = list(parts)
        resolved: list[str] = []
        hops = 0
        while pending:
            part = pending.pop(0)
            candidate = self._workspace.joinpath(*resolved, part)
            if not candidate.is_symlink():
                resolved.append(part)
                continue
            hops += 1
            if hops > 40:
                raise ValueError("workspace path has too many symlink levels")
            try:
                target = os.readlink(candidate)
            except OSError:
                raise ValueError("workspace symlink could not be read") from None
            if os.path.isabs(target):
                destination = Path(os.path.normpath(target))
            else:
                destination = Path(os.path.normpath(candidate.parent / target))
            try:
                relative = destination.relative_to(self._workspace)
            except ValueError:
                raise ValueError(
                    "workspace symlink target is outside the workspace"
                ) from None
            if destination == self._workspace:
                raise ValueError(
                    "workspace symlink target must not resolve to the workspace root"
                )
            target_parts = list(relative.parts)
            if any(not _component_allowed(item) for item in target_parts):
                raise ValueError("workspace symlink target is protected")
            pending = target_parts + pending
            resolved = []
        return resolved

    def _walk(self, parts: list[str], scan: _Scan) -> Iterator[list[str]]:
        if parts:
            if any(part.casefold() in _IGNORED_DIRECTORIES for part in parts[:-1]):
                return
            with self._directory(parts[:-1]) as parent:
                info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            if _regular(info):
                yield parts
                return
            if parts[-1].casefold() in _IGNORED_DIRECTORIES:
                return
        yield from self._walk_directory(parts, scan)

    def _walk_directory(self, parts: list[str], scan: _Scan) -> Iterator[list[str]]:
        entries = []
        with self._directory(parts) as directory, os.scandir(directory) as iterator:
            for entry in iterator:
                if not scan.remaining:
                    scan.truncated = True
                    break
                scan.remaining -= 1
                relative = [*parts, entry.name]
                if (
                    not _component_allowed(entry.name)
                    or len(relative) > 64
                    or len("/".join(relative)) > engine.MAX_PATH_LENGTH
                ):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if _regular(info):
                    entries.append((relative, False))
                elif (
                    stat.S_ISDIR(info.st_mode)
                    and entry.name.casefold() not in _IGNORED_DIRECTORIES
                ):
                    entries.append((relative, True))
        for relative, nested in sorted(entries):
            if not nested:
                yield relative
            elif scan.remaining:
                try:
                    yield from self._walk_directory(relative, scan)
                except OSError:
                    continue
            else:
                scan.truncated = True

    def _matching_files(
        self, path: str, pattern: str, scan: _Scan
    ) -> Iterator[list[str]]:
        root = [] if path == "." else path_parts(path)
        glob = _pattern_parts(pattern)
        for parts in self._walk(root, scan):
            relative = parts[len(root) :] if len(parts) > len(root) else parts[-1:]
            if engine.glob_matches(glob, relative):
                yield parts

    def _find_files(
        self, path: str = ".", pattern: str = "**", limit: int = 100
    ) -> dict:
        _integer(limit, "limit", 1, MAX_DIRECTORY_ENTRIES)
        scan = _Scan()
        files = []
        budget = _TOOL_OUTPUT_BUDGET
        for parts in self._matching_files(path, pattern, scan):
            relative = "/".join(parts)
            budget -= len(json.dumps(relative)) + 1
            if len(files) == limit or budget < 0:
                scan.truncated = True
                break
            files.append(relative)
        return {"files": files, "truncated": scan.truncated}

    def _grep(
        self,
        query: str,
        path: str = ".",
        pattern: str = "**",
        ignore_case: bool = False,
        limit: int = 100,
    ) -> dict:
        _integer(limit, "limit", 1, MAX_DIRECTORY_ENTRIES)
        if (
            not isinstance(query, str)
            or not 1 <= len(query) <= 512
            or query.splitlines() != [query]
            or type(ignore_case) is not bool
        ):
            raise ValueError(
                "grep requires a single-line text query and a boolean ignore_case"
            )
        _text_bytes(query)
        needle = query.casefold() if ignore_case else query
        scan = _Scan()
        matches = []
        bytes_read = 0
        output_budget = _TOOL_OUTPUT_BUDGET
        for parts in self._matching_files(path, pattern, scan):
            if bytes_read > MAX_SEARCH_BYTES - MAX_FILE_BYTES:
                scan.truncated = True
                break
            try:
                with self._directory(parts[:-1]) as directory:
                    data, _ = _read_data(directory, parts[-1])
                bytes_read += len(data)
                content = _decode(data)
            except (OSError, ValueError):
                continue
            relative = "/".join(parts)
            for line_no, line in enumerate(content.splitlines(), start=1):
                offset = (line.casefold() if ignore_case else line).find(needle)
                if offset < 0:
                    continue
                start = max(0, min(offset - 120, len(line) - 400))
                preview = line[start : start + 400]
                if start + 400 < len(line):
                    preview += "…"
                if start:
                    preview = "…" + preview
                match = {"path": relative, "line": line_no, "text": preview}
                output_budget -= len(json.dumps(match)) + 1
                if len(matches) == limit or output_budget < 0:
                    return {"matches": matches, "truncated": True}
                matches.append(match)
        return {"matches": matches, "truncated": scan.truncated}

    def _list_files(self, path: str = ".", limit: int = 100) -> dict:
        parts = [] if path == "." else path_parts(path)
        _integer(limit, "limit", 1, MAX_DIRECTORY_ENTRIES)
        entries = []
        truncated = False
        with self._directory(parts) as directory, os.scandir(directory) as iterator:
            for index, entry in enumerate(iterator):
                if index == MAX_DIRECTORY_SCAN:
                    truncated = True
                    break
                if not _component_allowed(entry.name):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    kind = "directory"
                elif _regular(info):
                    kind = "file"
                else:
                    continue
                if len(entries) == limit:
                    truncated = True
                    break
                entries.append({"name": entry.name, "type": kind})
        return {
            "path": path,
            "entries": sorted(entries, key=lambda entry: entry["name"]),
            "truncated": truncated,
        }

    def _read_file(self, path: str, start_line: int = 1, max_lines: int = 200) -> dict:
        parts = path_parts(path)
        _integer(start_line, "start_line", 1, MAX_FILE_BYTES + 1)
        _integer(max_lines, "max_lines", 1, MAX_READ_LINES)
        with self._directory(parts[:-1]) as directory:
            raw, _ = _read_data(directory, parts[-1])
        lines = _decode(raw).splitlines(keepends=True)
        selected = []
        remaining = MAX_READ_BYTES
        partial_line = False
        for line in lines[start_line - 1 : start_line - 1 + max_lines]:
            encoded = line.encode("utf-8")
            if len(encoded) > remaining:
                if not selected:
                    selected.append(
                        encoded[:remaining].decode("utf-8", errors="ignore")
                    )
                    partial_line = True
                break
            selected.append(line)
            remaining -= len(encoded)
        following = start_line + len(selected)
        return {
            "path": path,
            "digest": sha256(raw).hexdigest(),
            "start_line": start_line,
            "content": "".join(selected),
            "next_line": following if following <= len(lines) else None,
            "truncated": partial_line or following <= len(lines),
            "partial_line": partial_line,
        }

    def _read_entry(
        self, directory: int, name: str
    ) -> tuple[Entry | None, tuple | None]:
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return None, None
        if stat.S_ISDIR(info.st_mode):
            return Entry(0, None), _file_state(info)
        data, info = _read_data(directory, name)
        _decode(data)
        return Entry(info.st_mode & 0o777, data), _file_state(info)

    def _validate_change(
        self, change: Change, removing: set[str] | None = None
    ) -> _ChangeState:
        parts = path_parts(change.path)
        with self._directory(parts[:-1]) as directory:
            parent = _identity(os.fstat(directory))
            entry, fingerprint = self._read_entry(directory, parts[-1])
            if entry != change.before:
                raise ValueError(
                    f"workspace path changed since checkpoint: {change.path}"
                )
            if entry is not None and entry.data is None:
                with self._directory(parts) as child, os.scandir(child) as contents:
                    if any(
                        not removing or item.name not in removing for item in contents
                    ):
                        raise ValueError(
                            f"workspace directory is not empty: {change.path}"
                        )
        return _ChangeState(parent, fingerprint)

    def _replace_entry(
        self, change: Change, expected: _ChangeState
    ) -> tuple[int, int] | None:
        parts = path_parts(change.path)
        name = parts[-1]
        with self._directory(parts[:-1]) as directory:
            try:
                current = _file_state(
                    os.stat(name, dir_fd=directory, follow_symlinks=False)
                )
            except FileNotFoundError:
                current = None
            fingerprint = expected.entry
            if (
                current != fingerprint
                or _identity(os.fstat(directory)) != expected.parent
            ):
                raise ValueError(
                    f"workspace path changed during transaction: {change.path}"
                )
            target = change.after
            if target is None:
                if change.before is not None and change.before.data is None:
                    os.rmdir(name, dir_fd=directory)
                else:
                    os.unlink(name, dir_fd=directory)
            elif target.data is None:
                os.mkdir(name, mode=0o755, dir_fd=directory)
                return _identity(os.stat(name, dir_fd=directory, follow_symlinks=False))
            else:
                with _temporary_file(directory, target.data, target.mode) as temp:
                    if fingerprint is None:
                        os.link(
                            temp,
                            name,
                            src_dir_fd=directory,
                            dst_dir_fd=directory,
                            follow_symlinks=False,
                        )
                    else:
                        latest = os.stat(name, dir_fd=directory, follow_symlinks=False)
                        if not _regular(latest) or _file_state(latest) != fingerprint:
                            raise ValueError(
                                f"workspace path changed during transaction: {change.path}"
                            )
                        os.replace(
                            temp, name, src_dir_fd=directory, dst_dir_fd=directory
                        )
        return None

    def _apply_changes(self, changes: list[Change]) -> None:
        creating = set()
        removing: dict[str, set[str]] = {}
        states = []
        for change in changes:
            parent, _, name = change.path.rpartition("/")
            if parent in creating:
                if change.before is not None:
                    raise ValueError(f"unexpected existing entry: {change.path}")
                states.append(None)
            else:
                states.append(self._validate_change(change, removing.get(change.path)))
            if change.after is None:
                removing.setdefault(parent, set()).add(name)
            elif change.after.data is None:
                creating.add(change.path)
        applied: list[Change] = []
        created = {}
        try:
            for change, state in zip(changes, states, strict=True):
                if state is None:
                    state = _ChangeState(created[change.path.rpartition("/")[0]], None)
                elif change.path in removing:
                    current = self._validate_change(change)
                    if (
                        current.parent != state.parent
                        or current.entry is None
                        or state.entry is None
                        or current.entry[:2] != state.entry[:2]
                    ):
                        raise ValueError(
                            f"workspace directory changed during transaction: {change.path}"
                        )
                    state = current
                identity = self._replace_entry(change, state)
                applied.append(change)
                if identity is not None:
                    created[change.path] = identity
        except (OSError, ValueError):
            self._rollback(applied)
            raise

    def _rollback(self, applied: list[Change]) -> None:
        try:
            for change in reverse(applied):
                self._replace_entry(change, self._validate_change(change))
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"workspace transaction was interrupted and could not restore {change.path}"
            ) from exc

    def _commit(
        self,
        changes: list[Change],
        prepare: Callable[[list[Change]], list[Change]] | None = None,
    ) -> None:
        with self._history.locked() as directory, self._write_guard():
            history = self._history.load(directory)
            if prepare is not None:
                changes = prepare(changes)
            turn = self._turn.seq if self._turn is not None else None
            next_history = History(
                [*history.records, Checkpoint(changes, turn)],
                history.trimmed_through,
            )
            self._apply_changes(changes)
            try:
                self._history.save(directory, next_history)
            except (OSError, ValueError):
                self._rollback(changes)
                raise
        self._edited_paths.update(item.path for item in changes)

    def apply_worker_changes(
        self, changes: tuple[Change, ...], workspace_identity: tuple[int, int]
    ) -> None:
        """Apply one reviewed batch using Git file modes and exact base content."""
        if not self._allow_write:
            raise ValueError("workspace writes are disabled")

        def prepare(proposed: list[Change]) -> list[Change]:
            with self._directory([]) as directory:
                if _identity(os.fstat(directory)) != workspace_identity:
                    raise ValueError("worker proposal belongs to a different workspace")
            result = []
            for change in proposed:
                before, after = change.before, change.after
                if before is not None:
                    parts = path_parts(change.path)
                    with self._directory(parts[:-1]) as directory:
                        actual, _ = self._read_entry(directory, parts[-1])
                    if (
                        actual is None
                        or actual.data != before.data
                        or (actual.mode ^ before.mode) & 0o100
                    ):
                        raise ValueError(f"worker proposal base changed: {change.path}")
                    if after is not None:
                        mode = actual.mode
                        if (before.mode ^ after.mode) & 0o100:
                            mode = (
                                mode | ((mode & 0o444) >> 2)
                                if after.mode & 0o100
                                else mode & ~0o111
                            )
                        after = Entry(mode, after.data)
                    before = actual
                result.append(Change(change.path, before, after))
            return result

        if changes:
            try:
                with self._lock:
                    self._commit(list(changes), prepare)
            except OSError as exc:
                raise ValueError(
                    "worker proposal could not access a workspace path"
                ) from exc

    def _changes(self) -> str:
        try:
            with self._lock, self._history.locked() as directory:
                history = self._history.load(directory)
                return cumulative_diff(
                    [record.changes for record in history.records], MAX_READ_BYTES
                )
        except OSError as exc:
            raise ValueError("workspace checkpoints are inaccessible") from exc

    def _undo(self) -> str:
        try:
            with self._lock, self._history.locked() as directory, self._write_guard():
                history = self._history.load(directory)
                if not history.records:
                    return "No workspace changes to undo."
                keep = history.records[:-1]
                changes = reverse(history.records[-1].changes)
                self._apply_changes(changes)
                try:
                    self._history.save(
                        directory, History(keep, history.trimmed_through)
                    )
                except (OSError, ValueError):
                    self._rollback(changes)
                    raise
                remaining = {item.path for record in keep for item in record.changes}
                self._edited_paths.difference_update(
                    item.path for item in changes if item.path not in remaining
                )
        except OSError as exc:
            raise ValueError(
                "workspace undo could not access a checkpoint path"
            ) from exc
        paths = ", ".join(item.path for item in changes)
        return f"Undid workspace change to {paths}."

    def _preflight_rewind(self, remove: list[Checkpoint]) -> None:
        original: dict[str, Entry | None] = {}
        latest: dict[str, Entry | None] = {}
        for record in remove:
            for item in record.changes:
                if item.path in latest and latest[item.path] != item.before:
                    raise ValueError(
                        f"workspace path changed between checkpoints: {item.path}"
                    )
                original.setdefault(item.path, item.before)
                latest[item.path] = item.after
        for path, expected in latest.items():
            parts = path_parts(path)
            try:
                with self._directory(parts[:-1]) as directory:
                    entry, _ = self._read_entry(directory, parts[-1])
            except FileNotFoundError:
                entry = None
            if entry != expected:
                raise ValueError(f"workspace path changed since checkpoint: {path}")
            if entry is not None and entry.data is None:
                with self._directory(parts) as child, os.scandir(child) as contents:
                    if any(
                        original.get(f"{path}/{item.name}", entry) is not None
                        for item in contents
                    ):
                        raise ValueError(f"workspace directory is not empty: {path}")

    @contextmanager
    def timeline_changes(self, through: int | None) -> Iterator[Callable[[bool], int]]:
        """Hold the history lock until the caller's transcript transaction commits."""
        try:
            with self._lock, self._history.locked() as directory:
                if self._turn is not None:
                    raise ValueError("finish the active workspace turn first")
                history = self._history.load(directory)
                if through is None:
                    keep = [Checkpoint(record.changes) for record in history.records]
                    remove = []
                    updated = History(keep)
                else:
                    if history.trimmed_through > through:
                        raise ValueError(
                            "workspace checkpoints for this rewind have expired"
                        )
                    keep = []
                    remove = []
                    for record in history.records:
                        if record.turn is not None and record.turn > through:
                            remove.append(record)
                        else:
                            keep.append(record)
                    if remove and not self._allow_write:
                        raise ValueError(
                            "resume with --write to rewind workspace changes"
                        )
                    updated = History(keep, history.trimmed_through)

                applied: list[Change] = []
                saved = False

                def apply(require_history: bool) -> int:
                    nonlocal saved
                    if require_history and not history.exists:
                        raise ValueError(
                            "workspace checkpoints for this rewind are missing"
                        )
                    self._preflight_rewind(remove)
                    for record in reversed(remove):
                        changes = reverse(record.changes)
                        self._apply_changes(changes)
                        applied.extend(changes)
                    if updated != history:
                        self._history.save(directory, updated)
                        saved = True
                    return len(remove)

                try:
                    yield apply
                except BaseException:
                    self._rollback(applied)
                    if saved:
                        self._history.save(directory, history)
                    raise
                remaining = {item.path for record in keep for item in record.changes}
                self._edited_paths.difference_update(
                    item.path for item in applied if item.path not in remaining
                )
        except OSError as exc:
            raise ValueError(
                "workspace rewind could not access a checkpoint path"
            ) from exc

    def _current_file(self, path: str, expected_digest: str) -> Entry:
        parts = path_parts(path)
        _check_digest(expected_digest)
        with self._directory(parts[:-1]) as directory:
            raw, info = _read_data(directory, parts[-1])
            _decode(raw)
        if sha256(raw).hexdigest() != expected_digest:
            raise ValueError("workspace file digest is stale")
        return Entry(info.st_mode & 0o777, raw)

    def _plan_edit(self, path: str, expected_digest: str, old: str, new: str) -> Change:
        before, after = _text_bytes(old), _text_bytes(new)
        if not before or before == after:
            raise ValueError(
                "edit requires nonempty old content and distinct replacement"
            )
        original = self._current_file(path, expected_digest)
        assert original.data is not None
        offset = original.data.find(before)
        if offset < 0 or original.data.find(before, offset + 1) >= 0:
            raise ValueError("old content must match exactly once")
        result = original.data[:offset] + after + original.data[offset + len(before) :]
        if len(result) > MAX_FILE_BYTES:
            raise ValueError("updated workspace file exceeds 1 MiB")
        return Change(path, original, Entry(original.mode, result))

    def _edit_file(self, path: str, expected_digest: str, old: str, new: str) -> dict:
        change = self._plan_edit(path, expected_digest, old, new)
        self._commit([change])
        assert change.after is not None and change.after.data is not None
        return {"path": path, "digest": sha256(change.after.data).hexdigest()}

    def _edit_files(self, edits: list[dict]) -> dict:
        if not isinstance(edits, list) or not 1 <= len(edits) <= MAX_EDIT_FILES:
            raise ValueError(f"edits must contain 1 to {MAX_EDIT_FILES} file edits")
        changes = []
        paths = set()
        updated = []
        for edit in edits:
            if not isinstance(edit, dict) or edit.keys() != _EDIT_FIELDS.keys():
                raise ValueError("invalid file edit fields")
            change = self._plan_edit(**edit)
            if change.path in paths:
                raise ValueError("each path can only appear once in edit_files")
            paths.add(change.path)
            changes.append(change)
            assert change.after is not None and change.after.data is not None
            updated.append(
                {"path": change.path, "digest": sha256(change.after.data).hexdigest()}
            )
        self._commit(changes)
        return {"files": updated}

    def _create_file(self, path: str, content: str) -> dict:
        data = _text_bytes(content)
        self._commit([Change(path, None, Entry(0o644, data))])
        return {"path": path, "digest": sha256(data).hexdigest()}

    def _move_file(self, path: str, destination: str, expected_digest: str) -> dict:
        path_parts(destination)
        if path == destination:
            raise ValueError("move requires a distinct destination")
        original = self._current_file(path, expected_digest)
        self._commit(
            [Change(destination, None, original), Change(path, original, None)]
        )
        return {"path": destination, "previous_path": path, "digest": expected_digest}

    def _delete_file(self, path: str, expected_digest: str) -> dict:
        original = self._current_file(path, expected_digest)
        self._commit([Change(path, original, None)])
        return {"path": path}

    def _mkdir(self, path: str) -> dict:
        self._commit([Change(path, None, Entry(0, None))])
        return {"path": path}

    def _git_scope(self, path: str) -> list[str]:
        if path != ".":
            path_parts(path)
        scope = ["." if path == "." else f":(literal){path}"]
        protected = _BLOCKED_NAMES | _IGNORED_DIRECTORIES | {".env.*", ".h2-*"}
        for name in sorted(protected):
            scope += [
                f":(exclude,glob,icase)**/{name}",
                f":(exclude,glob,icase)**/{name}/**",
            ]
        return scope

    def _git_path(self, raw: bytes) -> str | None:
        try:
            path = raw.decode("utf-8")
            parts = path_parts(path)
        except (UnicodeError, ValueError):
            return None
        if any(part.casefold() in _IGNORED_DIRECTORIES for part in parts):
            return None
        return path

    def _git_status(self, path: str = ".") -> dict:
        git = Git(self._workspace)
        scope = self._git_scope(path)
        prefix, _ = git.run("rev-parse", "--show-prefix")
        prefix = prefix.removesuffix(b"\n")
        raw, truncated = git.run(
            "status",
            "--porcelain=v1",
            "-z",
            "--no-renames",
            "--untracked-files=all",
            "--ignore-submodules=all",
            "--",
            *scope,
        )
        output = []
        for record in raw.split(b"\0")[:-1]:
            if not record[3:].startswith(prefix):
                continue
            relative = self._git_path(record[3 + len(prefix) :])
            if relative is not None:
                output.append(record[:3].decode("ascii") + relative)
        return _text_output("\n".join(output), truncated)

    def _git_blob(self, git: Git, mode: bytes, revision: bytes) -> Entry | None:
        if mode == b"000000":
            return None
        if mode not in {b"100644", b"100755"}:
            raise ValueError("unsupported Git file type")
        data, truncated = git.run(
            "cat-file", "blob", revision.decode("ascii"), limit=MAX_FILE_BYTES
        )
        if truncated or b"\0" in data:
            raise ValueError("Git blob is large or binary")
        _decode(data)
        return Entry(int(mode[-3:], 8), data)

    def _git_diff(self, path: str = ".", staged: bool = False) -> dict:
        if type(staged) is not bool:
            raise ValueError("staged must be a boolean")
        git = Git(self._workspace)
        raw, truncated = git.run(
            "diff",
            *(["--cached"] if staged else []),
            "--raw",
            "--no-abbrev",
            "-z",
            "--relative",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--ignore-submodules=all",
            "--",
            *self._git_scope(path),
        )
        output = bytearray()
        entries = raw.split(b"\0")[:-1]
        for index, (metadata, name) in enumerate(zip(entries[::2], entries[1::2])):
            if index == 24:
                truncated = True
                break
            relative = self._git_path(name)
            if relative is None:
                continue
            old_mode, new_mode, old_id, new_id, _ = metadata[1:].split()
            try:
                before = self._git_blob(git, old_mode, old_id)
                if staged:
                    after = self._git_blob(git, new_mode, new_id)
                else:
                    parts = path_parts(relative)
                    try:
                        with self._directory(parts[:-1]) as directory:
                            after, _ = self._read_entry(directory, parts[-1])
                    except FileNotFoundError:
                        after = None
                    if after is not None and after.data is None:
                        after = None
            except (OSError, ValueError):
                diff = f"{relative}: diff unavailable for this path\n"
            else:
                diff = text_diff(relative, before, after)
            data = diff.encode("utf-8")
            if len(output) + len(data) > MAX_READ_BYTES:
                output.extend(data[: MAX_READ_BYTES - len(output)])
                truncated = True
                break
            output.extend(data)
        return _text_output(output.decode("utf-8", errors="ignore"), truncated)

    def _git_log(self, path: str = ".", limit: int = 10) -> dict:
        _integer(limit, "limit", 1, 50)
        git = Git(self._workspace)
        scope = self._git_scope(path)
        git.run("rev-parse", "--show-prefix")
        raw, truncated = git.run(
            "log",
            "--no-show-signature",
            "--format=%h %s",
            f"-{limit}",
            "--",
            *scope,
            optional=True,
        )
        return _text_output(raw.decode("utf-8", errors="replace"), truncated)

    def _instructions(self, prompt: str) -> str:
        parents: dict[tuple[str, ...], None] = {(): None}
        references = {}
        for index, match in enumerate(_REFERENCE.finditer(prompt[:32_000])):
            if index == 24:
                break
            double_quoted, single_quoted, bare = match.groups()
            reference = (
                bare.rstrip(".,:;!?") if bare else double_quoted or single_quoted
            )
            try:
                parts = path_parts(reference.removeprefix("./"))
            except ValueError:
                continue
            try:
                with self._directory(parts[:-1]) as directory:
                    info = os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)
                    is_dir = stat.S_ISDIR(info.st_mode)
            except (OSError, ValueError):
                is_dir = False
            if not is_dir:
                references["/".join(parts)] = None
            for depth in range(1, len(parts) + int(is_dir)):
                parents[tuple(parts[:depth])] = None
        sections = []
        remaining = MAX_INSTRUCTION_BYTES
        files: dict[str, None] = {}
        for parts in parents:
            for name in ("AGENTS.md", "CLAUDE.md"):
                files["/".join((*parts, name))] = None
        for path in files | references:
            if remaining <= 0:
                sections.append("[Workspace references truncated]")
                break
            chunks = []
            start_line = 1
            file_truncated = False
            while True:
                try:
                    data = self._read_file(
                        path, start_line=start_line, max_lines=MAX_READ_LINES
                    )
                except (OSError, ValueError):
                    chunks = []
                    break
                chunks.append(data["content"])
                following = data["next_line"]
                if following is None or data["partial_line"]:
                    break
                if sum(len(chunk.encode("utf-8")) for chunk in chunks) >= remaining:
                    file_truncated = True
                    break
                if following <= start_line:
                    file_truncated = True
                    break
                start_line = following
            if not chunks:
                continue
            content = "".join(chunks)
            if not content.strip():
                continue
            text = f"### {path}\n{content.rstrip()}\n"
            encoded = text.encode("utf-8")
            if len(encoded) > remaining or file_truncated:
                sections.append(
                    encoded[:remaining].decode("utf-8", errors="ignore")
                )
                sections.append("[Workspace references truncated]")
                break
            sections.append(text)
            remaining -= len(encoded)
        return "\n".join(sections)

    def _run_checks(self, cancelled: Event) -> dict:
        with self._lock:
            snapshot = self._snapshot(self._session.inspect)
            spec = snapshot["spec"]
            paths = []
            names = []
            if spec["rules"] and not cancelled.is_set():
                edited_paths = set(self._edited_paths)
                with self._history.locked() as directory:
                    edited_paths.update(
                        item.path
                        for record in self._history.load(directory).records
                        for item in record.changes
                    )
                paths = engine.changed_paths(self._workspace, include=edited_paths)
                names = engine.plan(spec, paths, set(self._catalog))
            receipts = (
                engine.run_checks(
                    names,
                    self._catalog,
                    self._workspace,
                    cancelled=cancelled,
                    include_output=self._files,
                )
                if names
                else []
            )
        retry_limits = {
            action["check"]: rule["on_failure"]["max_retries"]
            for rule in spec["rules"]
            for action in rule["actions"]
        }
        return {
            "digest": snapshot["digest"],
            "changed_paths": paths,
            "checks": names,
            "receipts": [
                {**receipt, "max_retries": retry_limits[receipt["name"]]}
                for receipt in receipts
            ],
        }
