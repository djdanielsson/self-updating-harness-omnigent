"""Bounded workspace operations and session tools for the standalone harness."""

import asyncio
import os
import re
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from threading import Event, RLock
from typing import Any

from . import engine

MAX_FILE_BYTES = 1024 * 1024
MAX_READ_BYTES = 24_000
MAX_DIRECTORY_ENTRIES = 200
MAX_DIRECTORY_SCAN = 4096
MAX_READ_LINES = 500
_DIGEST = re.compile(r"[0-9a-f]{64}")
_BLOCKED_NAMES = frozenset(
    {
        ".agents",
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
_EXPECTED_DIGEST = {"type": "string", "pattern": "^[0-9a-f]{64}$"}

# Each entry supplies an OpenAI-compatible description, properties and required fields.
_FILE_TOOLS = {
    "list_files": (
        "List immediate workspace files and directories. Use '.' for the root.",
        {
            "path": _PATH | {"default": "."},
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_DIRECTORY_ENTRIES,
                "default": 100,
            },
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
        {
            "path": _PATH,
            "expected_digest": _EXPECTED_DIGEST,
            "old": {"type": "string", "minLength": 1},
            "new": {"type": "string"},
        },
        ["path", "expected_digest", "old", "new"],
    ),
    "create_file": (
        "Create a UTF-8 file inside an existing workspace directory. The path must be unused.",
        {"path": _PATH, "content": {"type": "string"}},
        ["path", "content"],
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
            "Update the private adaptive draft with schema 1 and the current base digest. Include "
            "add_rules, policy, or both. Policy accepts guidance, context_messages (4 to 60), "
            "and planning ('direct' or 'plan_first'). Each added rule has id, when with "
            "changed_paths, before='finish', actions listing approved {'check': ID} entries, "
            "and on_failure with return_to='repair', max_retries 0 or 1, and exhausted='report_blocked'."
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
_WRITES = frozenset({"edit_file", "create_file"})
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
)


def _component_allowed(component: str) -> bool:
    folded = component.casefold()
    return (
        component not in {"", ".", ".."}
        and folded not in _BLOCKED_NAMES
        and not folded.startswith((".env.", ".h2-"))
        and not any(char in "\\:" or not char.isprintable() for char in component)
    )


def _path_parts(path: object) -> list[str]:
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
    if b"\0" in raw:
        raise ValueError("workspace file must contain UTF-8 text")
    return raw, after


def _decode(raw: bytes) -> str:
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
    ) -> None:
        if files and (os.name != "posix" or not hasattr(os, "O_NOFOLLOW")):
            raise ValueError(
                "standalone file tools require POSIX directory descriptors"
            )
        self._workspace = engine._workspace(workspace)
        engine.validate_catalog(catalog)
        self._catalog = deepcopy(catalog)
        self._session = session
        self._tool_specs = dict(_SESSION_TOOLS)
        if files:
            self._tool_specs.update(
                {
                    name: spec
                    for name, spec in _FILE_TOOLS.items()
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
        return await asyncio.to_thread(self._dispatch, name, arguments)

    async def snapshot(self) -> dict:
        return await asyncio.to_thread(self._snapshot, self._session.inspect)

    async def verify(self) -> list[dict]:
        return (await self.call("run_checks", {}))["receipts"]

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

    def _dispatch(self, name: str, arguments: dict) -> dict:
        if name == "inspect":
            return self._snapshot(self._session.inspect)
        if name == "propose_patch":
            return self._snapshot(self._session.propose, arguments["patch"])
        if name == "revert":
            _check_digest(arguments["expected_digest"])
            return self._snapshot(self._session.revert, arguments["expected_digest"])
        try:
            with self._lock:
                return getattr(self, f"_{name}")(**arguments)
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
        directory = os.open(self._workspace, _DIRECTORY_FLAGS)
        try:
            for part in parts:
                child = os.open(part, _DIRECTORY_FLAGS, dir_fd=directory)
                os.close(directory)
                directory = child
            yield directory
        finally:
            os.close(directory)

    def _list_files(self, path: str = ".", limit: int = 100) -> dict:
        parts = [] if path == "." else _path_parts(path)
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
        parts = _path_parts(path)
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

    def _edit_file(self, path: str, expected_digest: str, old: str, new: str) -> dict:
        parts = _path_parts(path)
        _check_digest(expected_digest)
        before, after = _text_bytes(old), _text_bytes(new)
        if not before or before == after:
            raise ValueError(
                "edit requires nonempty old content and distinct replacement"
            )
        with self._directory(parts[:-1]) as directory:
            name = parts[-1]
            original, info = _read_data(directory, name)
            _decode(original)
            if sha256(original).hexdigest() != expected_digest:
                raise ValueError("workspace file digest is stale")
            offset = original.find(before)
            if offset < 0 or original.find(before, offset + 1) >= 0:
                raise ValueError("old content must match exactly once")
            result = original[:offset] + after + original[offset + len(before) :]
            if len(result) > MAX_FILE_BYTES:
                raise ValueError("updated workspace file exceeds 1 MiB")
            with _temporary_file(directory, result, info.st_mode & 0o777) as temp:
                latest = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if not _regular(latest) or _file_state(info) != _file_state(latest):
                    raise ValueError("workspace file changed before the edit")
                os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
        self._edited_paths.add(path)
        return {"path": path, "digest": sha256(result).hexdigest()}

    def _create_file(self, path: str, content: str) -> dict:
        parts = _path_parts(path)
        data = _text_bytes(content)
        with (
            self._directory(parts[:-1]) as directory,
            _temporary_file(directory, data, 0o644) as temp,
        ):
            os.link(
                temp,
                parts[-1],
                src_dir_fd=directory,
                dst_dir_fd=directory,
                follow_symlinks=False,
            )
        self._edited_paths.add(path)
        return {"path": path, "digest": sha256(data).hexdigest()}

    def _run_checks(self, cancelled: Event) -> dict:
        with self._lock:
            snapshot = self._snapshot(self._session.inspect)
            spec = snapshot["spec"]
            paths = []
            names = []
            if spec["rules"] and not cancelled.is_set():
                paths = engine.changed_paths(
                    self._workspace, include=self._edited_paths
                )
                names = engine.plan(spec, paths, set(self._catalog))
            receipts = (
                engine.run_checks(
                    names, self._catalog, self._workspace, cancelled=cancelled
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
