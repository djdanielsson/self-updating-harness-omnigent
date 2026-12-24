"""Private, bounded history for standalone workspace file transactions."""

import base64
import json
import os
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from difflib import unified_diff
from pathlib import Path

MAX_UNDO_STEPS = 24
_MAX_HISTORY_BYTES = 32 * 1024 * 1024
_MAX_FILE_BYTES = 1024 * 1024
_MAX_DIFF_INPUT = 24_000
_MAX_DIFF_LINES = 400
_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


@dataclass(frozen=True)
class Entry:
    mode: int
    data: bytes | None  # None represents a directory.


@dataclass(frozen=True)
class Change:
    path: str
    before: Entry | None
    after: Entry | None


@dataclass(frozen=True)
class Checkpoint:
    changes: list[Change]
    turn: int | None = None


@dataclass(frozen=True)
class History:
    records: list[Checkpoint] = field(default_factory=list)
    trimmed_through: int = 0
    exists: bool = field(default=True, compare=False)


def reverse(changes: list[Change]) -> list[Change]:
    return [Change(item.path, item.after, item.before) for item in reversed(changes)]


def _encode(entry: Entry | None) -> list | None:
    if entry is None:
        return None
    return [
        entry.mode,
        base64.b64encode(entry.data).decode("ascii")
        if entry.data is not None
        else None,
    ]


def _decode(value: list | None) -> Entry | None:
    if value is None:
        return None
    mode, encoded = value
    if type(mode) is not int or not 0 <= mode <= 0o777:
        raise ValueError("invalid checkpoint file mode")
    data = base64.b64decode(encoded, validate=True) if encoded is not None else None
    if data is not None and (len(data) > _MAX_FILE_BYTES or b"\0" in data):
        raise ValueError("invalid checkpoint file content")
    if data is not None:
        data.decode("utf-8")
    return Entry(mode, data)


def _private_regular(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == os.getuid()
        and info.st_mode & 0o077 == 0
    )


class WorkspaceHistory:
    """Keep checkpoints in memory or in a private directory outside the checkout."""

    def __init__(self, workspace: Path, directory: Path | None):
        self._workspace = workspace
        self._directory = directory.resolve() if directory is not None else None
        if self._directory is not None and self._directory.is_relative_to(workspace):
            raise ValueError("keep workspace checkpoints outside the workspace")
        self._memory = History(exists=False)

    @contextmanager
    def locked(self) -> Iterator[int | None]:
        if self._directory is None:
            yield None
            return
        import fcntl

        self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = os.open(
            self._directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        try:
            info = os.fstat(directory)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("workspace checkpoint directory must be private")
            fd = os.open(
                "lock",
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600,
                dir_fd=directory,
            )
            try:
                if not _private_regular(os.fstat(fd)):
                    raise ValueError("invalid workspace checkpoint lock")
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield directory
            finally:
                os.close(fd)
        finally:
            os.close(directory)

    def load(self, directory: int | None) -> History:
        if directory is None:
            return self._memory
        try:
            fd = os.open("history.json", _READ_FLAGS, dir_fd=directory)
        except FileNotFoundError:
            return History(exists=False)
        with os.fdopen(fd, "rb") as stream:
            if not _private_regular(os.fstat(stream.fileno())):
                raise ValueError("invalid workspace checkpoint file")
            raw = stream.read(_MAX_HISTORY_BYTES + 1)
        if len(raw) > _MAX_HISTORY_BYTES:
            raise ValueError("workspace checkpoint history exceeds the size limit")
        try:
            payload = json.loads(raw)
            version = payload["version"]
            if version not in {1, 2} or payload["workspace"] != str(self._workspace):
                raise ValueError("checkpoint history belongs to another workspace")
            trimmed = payload["trimmed_through"] if version == 2 else 0
            if type(trimmed) is not int or not 0 <= trimmed < 2**63:
                raise ValueError("invalid checkpoint retention boundary")
            records = []
            for record in payload["records"]:
                turn, changes = record if version == 2 else (None, record)
                if turn is not None and (type(turn) is not int or not 0 < turn < 2**63):
                    raise ValueError("invalid checkpoint turn")
                records.append(
                    Checkpoint(
                        [
                            Change(path, _decode(before), _decode(after))
                            for path, before, after in changes
                        ],
                        turn,
                    )
                )
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError) as exc:
            raise ValueError("invalid workspace checkpoint history") from exc
        if len(records) > MAX_UNDO_STEPS:
            raise ValueError("workspace checkpoint history exceeds the undo limit")
        return History(records, trimmed)

    def save(self, directory: int | None, history: History) -> None:
        records = history.records[-MAX_UNDO_STEPS:]
        dropped = len(history.records) - len(records)
        encoded = [
            json.dumps(
                [
                    record.turn,
                    [
                        [item.path, _encode(item.before), _encode(item.after)]
                        for item in record.changes
                    ],
                ],
                ensure_ascii=True,
                separators=(",", ":"),
            )
            for record in records
        ]
        header = {"version": 2, "workspace": str(self._workspace)}
        remaining = sum(map(len, encoded)) + len(json.dumps(header)) + len(encoded) + 50
        while remaining > _MAX_HISTORY_BYTES and len(encoded) > 1:
            remaining -= len(encoded.pop(0)) + 1
            records = records[1:]
            dropped += 1
        if remaining > _MAX_HISTORY_BYTES:
            raise ValueError("workspace transaction exceeds the checkpoint size limit")
        trimmed = max(
            [history.trimmed_through]
            + [record.turn or 0 for record in history.records[:dropped]]
        )
        if directory is None:
            self._memory = History(records, trimmed)
            return
        header["trimmed_through"] = trimmed
        prefix = json.dumps(header, ensure_ascii=True)[:-1]
        data = (prefix + ',"records":[' + ",".join(encoded) + "]}").encode("ascii")
        name = f".history-{secrets.token_hex(12)}"
        fd = os.open(
            name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, "history.json", src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            try:
                os.unlink(name, dir_fd=directory)
            except FileNotFoundError:
                pass


def text_diff(path: str, before: Entry | None, after: Entry | None) -> str:
    if before == after:
        return ""
    if before is not None and before.data is None:
        return f"Removed directory {path}/\n"
    if after is not None and after.data is None:
        return f"Created directory {path}/\n"
    previous = before.data if before is not None else b""
    current = after.data if after is not None else b""
    assert previous is not None and current is not None
    if max(len(previous), len(current)) > _MAX_DIFF_INPUT:
        return f"{path}: diff omitted for large file ({len(previous)} → {len(current)} bytes)\n"
    previous_lines = previous.decode().splitlines(keepends=True)
    current_lines = current.decode().splitlines(keepends=True)
    if max(len(previous_lines), len(current_lines)) > _MAX_DIFF_LINES:
        return f"{path}: diff omitted for large file ({len(previous_lines)} → {len(current_lines)} lines)\n"
    diff = "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        for line in unified_diff(
            previous_lines,
            current_lines,
            fromfile=f"a/{path}" if before is not None else "/dev/null",
            tofile=f"b/{path}" if after is not None else "/dev/null",
        )
    )
    if before is not None and after is not None and before.mode != after.mode:
        diff = f"{path}: mode {before.mode:04o} → {after.mode:04o}\n" + diff
    if not diff:
        diff = f"{'Created' if before is None else 'Removed'} empty file {path}\n"
    return diff


def cumulative_diff(records: list[list[Change]], max_bytes: int) -> str:
    changes: dict[str, Change] = {}
    for record in records:
        for item in record:
            before = changes[item.path].before if item.path in changes else item.before
            changes[item.path] = Change(item.path, before, item.after)
    output = bytearray()
    for path, item in sorted(changes.items()):
        diff = text_diff(path, item.before, item.after).encode("utf-8")
        if len(output) + len(diff) > max_bytes:
            output.extend(diff[: max_bytes - len(output)])
            return output.decode("utf-8", errors="ignore") + "\n[Diff truncated]\n"
        output.extend(diff)
    return output.decode("utf-8") or "No workspace file changes recorded."
