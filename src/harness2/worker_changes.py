"""Private worker checkouts and bounded, reviewable file transactions."""

import json
import stat
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import mkdtemp

from .workspace import WorkspaceTools, _identity, path_parts
from .workspace_git import Git
from .workspace_history import (
    _MAX_DIFF_INPUT,
    _MAX_DIFF_LINES,
    Change,
    Entry,
    text_diff,
)
from .worktrees import _checkout_workspace, _git, _git_path, _state_root

_MAX_FILES = 32
_MAX_DIFF_BYTES = 96_000
_MAX_DIRECTORIES = 128
_GIT_METADATA_LIMIT = 256_000
_DIRECTORY = Entry(0, None)
_FILE_MODES = {b"100644": 0o644, b"100755": 0o755}


@dataclass(frozen=True)
class WorkerProposal:
    """An immutable snapshot that can be reviewed after the checkout closes."""

    workspace: Path
    workspace_identity: tuple[int, int]
    changes: tuple[Change, ...]
    diff: str
    digest: str

    @property
    def paths(self) -> list[str]:
        return [item.path for item in self.changes if item.after != _DIRECTORY]


def _encode(entry: Entry | None) -> list | None:
    if entry is None:
        return None
    return [entry.mode, entry.data.decode() if entry.data is not None else None]


def _decode(value: object) -> Entry | None:
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 2 or type(value[0]) is not int:
        raise ValueError("invalid worker proposal entry")
    mode, content = value
    if mode == 0 and content is None:
        return _DIRECTORY
    if mode not in _FILE_MODES.values() or not isinstance(content, str):
        raise ValueError("unsupported worker proposal file type")
    if (
        len(content) > _MAX_DIFF_INPUT
        or len(content.splitlines()) > _MAX_DIFF_LINES
        or "\0" in content
    ):
        raise ValueError("worker changes must contain bounded UTF-8 text")
    try:
        raw = content.encode()
    except UnicodeError:
        raise ValueError("worker changes must contain bounded UTF-8 text") from None
    if len(raw) > _MAX_DIFF_INPUT:
        raise ValueError("worker changes must contain bounded UTF-8 text")
    return Entry(mode, raw)


def _payload(
    workspace: Path, identity: tuple[int, int], changes: tuple[Change, ...]
) -> dict:
    return {
        "version": 1,
        "workspace": str(workspace),
        "identity": list(identity),
        "changes": [
            [item.path, _encode(item.before), _encode(item.after)] for item in changes
        ],
    }


def serialize_proposal(proposal: WorkerProposal) -> dict:
    """Return the JSON-compatible snapshot, including its review digest."""
    return _payload(
        proposal.workspace, proposal.workspace_identity, proposal.changes
    ) | {"digest": proposal.digest}


def _build_proposal(
    workspace: Path, identity: tuple[int, int], changes: tuple[Change, ...]
) -> WorkerProposal:
    paths = set()
    directories = set()
    needed = set()
    files = 0
    diffs = []
    for item in changes:
        parts = path_parts(item.path)
        if item.path in paths or item.before == item.after or item.before == _DIRECTORY:
            raise ValueError("invalid or overlapping worker proposal changes")
        parents = {"/".join(parts[:depth]) for depth in range(1, len(parts))}
        if (parents & paths) - directories:
            raise ValueError("worker proposals cannot replace files with directories")
        paths.add(item.path)
        if item.after == _DIRECTORY:
            if item.before is not None:
                raise ValueError(
                    "worker proposals cannot replace files with directories"
                )
            directories.add(item.path)
        else:
            files += 1
            if item.before is None:
                needed.update(parents & directories)
        diffs.append(text_diff(item.path, item.before, item.after))
    if (
        directories != needed
        or len(directories) > _MAX_DIRECTORIES
        or files > _MAX_FILES
    ):
        raise ValueError("worker proposal has too many changes or unused directories")
    diff = "".join(diffs)
    if len(diff.encode()) > _MAX_DIFF_BYTES:
        raise ValueError("worker proposal exceeds the review diff size limit")
    data = _payload(workspace, identity, changes)
    digest = sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode())
    return WorkerProposal(workspace, identity, changes, diff, digest.hexdigest())


def deserialize_proposal(data: object) -> WorkerProposal:
    """Validate the entire saved snapshot and recompute the content digest and diff."""
    if (
        not isinstance(data, dict)
        or data.keys() != {"version", "workspace", "identity", "changes", "digest"}
        or type(data["version"]) is not int
        or data["version"] != 1
        or not isinstance(data["workspace"], str)
        or not Path(data["workspace"]).is_absolute()
        or not isinstance(data["identity"], list)
        or len(data["identity"]) != 2
        or any(type(value) is not int or value < 0 for value in data["identity"])
        or not isinstance(data["changes"], list)
        or len(data["changes"]) > _MAX_FILES + _MAX_DIRECTORIES
    ):
        raise ValueError("invalid worker proposal")
    changes = []
    for item in data["changes"]:
        if not isinstance(item, list) or len(item) != 3:
            raise ValueError("invalid worker proposal change")
        path, before, after = item
        path_parts(path)
        changes.append(Change(path, _decode(before), _decode(after)))
    proposal = _build_proposal(
        Path(data["workspace"]), tuple(data["identity"]), tuple(changes)
    )
    if proposal.digest != data["digest"]:
        raise ValueError("worker proposal digest mismatch")
    return proposal


def apply_proposal(proposal: WorkerProposal, parent_files: WorkspaceTools) -> list[str]:
    """Apply reviewed changes in one checkpoint, conditional on their original content."""
    verified = deserialize_proposal(serialize_proposal(proposal))
    if verified != proposal or parent_files.workspace != proposal.workspace:
        raise ValueError("worker proposal does not match the reviewed workspace")
    parent_files.apply_worker_changes(proposal.changes, proposal.workspace_identity)
    return proposal.paths


def _directory_identity(path: Path) -> tuple[int, int]:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("worker checkout directory has changed")
    return _identity(info)


def _safe_filters(workspace: Path) -> tuple[str, ...]:
    keys, truncated = Git(workspace).run(
        "config",
        "--null",
        "--name-only",
        "--get-regexp",
        r"^filter\..*\.(clean|smudge|process|required)$",
        optional=True,
    )
    if truncated:
        raise ValueError("Git filter configuration exceeds the worker limit")
    return tuple(
        f"{key}={'false' if key.endswith('.required') else ''}"
        for key in keys.decode("utf-8").split("\0")
        if key
    )


class WorkerCheckout:
    """An owned detached checkout based on the parent session's committed HEAD."""

    @classmethod
    def create(cls, parent_workspace: Path) -> "WorkerCheckout":
        parent = parent_workspace.resolve(strict=True)
        original = _git_path(parent, "--show-toplevel")
        subdirectory = parent.relative_to(original)
        repository = _git_path(parent, "--git-common-dir")
        parent_identity = _directory_identity(parent)
        head = _git(parent, "rev-parse", "--verify", "HEAD^{commit}")
        filters = _safe_filters(parent)
        container = Path(mkdtemp(prefix="worker-", dir=_state_root(original)))
        checkout = container / "checkout"
        added = False
        try:
            _git(
                parent,
                "worktree",
                "add",
                "--detach",
                "--",
                str(checkout),
                head,
                config=(*filters, "core.sparseCheckout=false"),
            )
            added = True
            return cls(
                parent,
                parent_identity,
                original,
                repository,
                container,
                checkout,
                subdirectory,
                head,
            )
        except BaseException:
            if added or checkout.is_dir():
                _git(parent, "worktree", "remove", "--force", "--", str(checkout))
            container.rmdir()
            raise

    def __init__(
        self,
        parent: Path,
        parent_identity: tuple[int, int],
        original: Path,
        repository: Path,
        container: Path,
        checkout: Path,
        subdirectory: Path,
        head: str,
    ) -> None:
        self.workspace = _checkout_workspace(checkout, subdirectory)
        self._parent = parent
        self._parent_identity = parent_identity
        self._original = original
        self._repository = repository
        self._container = container
        self._container_identity = _directory_identity(container)
        self._checkout = checkout
        self._checkout_identity = _directory_identity(checkout)
        self._workspace_identity = _directory_identity(self.workspace)
        self._git_directory = _git_path(checkout, "--absolute-git-dir")
        self._head = head
        self._closed = False

    def _verify_checkout(self) -> None:
        if (
            self._closed
            or _directory_identity(self._container) != self._container_identity
            or _directory_identity(self._checkout) != self._checkout_identity
            or self.workspace.resolve() != self.workspace
            or _directory_identity(self.workspace) != self._workspace_identity
            or _git_path(self._checkout, "--show-toplevel") != self._checkout
            or _git_path(self._checkout, "--git-common-dir") != self._repository
            or _git_path(self._checkout, "--absolute-git-dir") != self._git_directory
            or _git(self._checkout, "rev-parse", "--verify", "HEAD^{commit}")
            != self._head
        ):
            raise ValueError("worker checkout has changed or closed")

    def _changed_paths(self, git: Git) -> list[str]:
        filters = _safe_filters(self.workspace)
        config = [
            option
            for setting in (
                *filters,
                "core.hooksPath=/dev/null",
                "core.fileMode=true",
                "core.ignoreStat=false",
            )
            for option in ("-c", setting)
        ]
        raw, truncated = git.run(
            *config,
            "status",
            "--porcelain=v1",
            "-z",
            "--no-renames",
            "--untracked-files=all",
            "--ignore-submodules=none",
            "--",
            ".",
            limit=_GIT_METADATA_LIMIT,
        )
        if truncated:
            raise ValueError("worker Git status exceeds the proposal size limit")
        prefix = self.workspace.relative_to(self._checkout).as_posix()
        prefix = b"" if prefix == "." else prefix.encode() + b"/"
        paths = []
        for record in raw.split(b"\0")[:-1]:
            name = record[3:]
            if not name.startswith(prefix):
                raise ValueError("worker Git status is outside the workspace")
            try:
                path = name[len(prefix) :].decode("utf-8")
            except UnicodeError:
                raise ValueError("worker path is not UTF-8") from None
            path_parts(path)
            paths.append(path)
            if len(paths) > _MAX_FILES:
                raise ValueError("worker changed too many files")
        return sorted(set(paths))

    @staticmethod
    def _read_file(files: WorkspaceTools, path: str) -> Entry | None:
        parts = path_parts(path)
        try:
            with files._directory(parts[:-1]) as directory:
                entry, _ = files._read_entry(directory, parts[-1])
        except FileNotFoundError:
            return None
        if entry is None:
            return None
        if entry.data is None:
            raise ValueError(f"unsupported worker file type: {path}")
        return _decode([0o755 if entry.mode & 0o100 else 0o644, entry.data.decode()])

    def _base_files(self, git: Git, files: list[str]) -> dict[str, Entry]:
        if not files:
            return {}
        raw, truncated = git.run(
            "--literal-pathspecs",
            "ls-tree",
            "-z",
            self._head,
            "--",
            *files,
            limit=_GIT_METADATA_LIMIT,
        )
        if truncated:
            raise ValueError("worker base tree exceeds the proposal size limit")
        base = {}
        for record in raw.split(b"\0")[:-1]:
            metadata, name = record.split(b"\t", 1)
            mode, _, object_id = metadata.split()
            path = name.decode("utf-8")
            if mode not in _FILE_MODES:
                raise ValueError(f"unsupported worker base file type: {path}")
            data, truncated = git.run(
                "cat-file", "blob", object_id.decode("ascii"), limit=_MAX_DIFF_INPUT
            )
            if truncated:
                raise ValueError(f"worker file exceeds the review size limit: {path}")
            try:
                base[path] = _decode([_FILE_MODES[mode], data.decode()])
            except UnicodeError:
                raise ValueError(f"worker file is not UTF-8: {path}") from None
        return base

    def changes(self) -> WorkerProposal:
        """Snapshot tracked and unignored changes inside the worker workspace."""
        try:
            self._verify_checkout()
            git = Git(self.workspace)
            paths = self._changed_paths(git)
            baseline = self._base_files(git, paths)
            files = WorkspaceTools(workspace=self.workspace, catalog={}, session=None)
            changes = []
            needed = {}
            for path in paths:
                before, after = baseline.get(path), self._read_file(files, path)
                if before == after:
                    continue
                if before is None:
                    parts = path_parts(path)
                    for depth in range(1, len(parts)):
                        parent = "/".join(parts[:depth])
                        if parent in needed:
                            continue
                        root = self.workspace.relative_to(self._checkout) / parent
                        kind, _ = git.run(
                            "cat-file",
                            "-t",
                            f"{self._head}:{root.as_posix()}",
                            optional=True,
                        )
                        if kind not in {b"", b"tree\n"}:
                            raise ValueError(
                                f"unsupported worker parent path: {parent}"
                            )
                        needed[parent] = kind == b""
                changes.append(Change(path, before, after))
            dirs = [
                Change(path, None, _DIRECTORY)
                for path, missing in sorted(needed.items())
                if missing
            ]
            return _build_proposal(
                self._parent, self._parent_identity, tuple(dirs + changes)
            )
        except OSError as exc:
            raise ValueError("worker checkout path is inaccessible") from exc

    def apply(
        self, proposal: WorkerProposal, parent_files: WorkspaceTools
    ) -> list[str]:
        return apply_proposal(proposal, parent_files)

    def close(self) -> None:
        """Remove just this owned worktree, leaving other checkouts intact."""
        if self._closed:
            return
        if (
            _directory_identity(self._container) != self._container_identity
            or _directory_identity(self._checkout) != self._checkout_identity
            or _git_path(self._original, "--git-common-dir") != self._repository
        ):
            raise ValueError("worker checkout has changed and cannot be removed safely")
        _git(self._original, "worktree", "remove", "--force", "--", str(self._checkout))
        self._closed = True
        self._container.rmdir()
