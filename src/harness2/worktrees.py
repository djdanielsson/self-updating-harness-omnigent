"""Opt-in Git working trees that persist with standalone sessions."""

import os
import subprocess
from pathlib import Path
from tempfile import mkdtemp

from sqlalchemy import Column, MetaData, String, Table, Text, insert, inspect, select
from sqlalchemy.schema import CreateTable

from .schema import label, session_record
from .store import Store

_worktrees = Table(
    "h2_session_worktrees",
    MetaData(),
    Column("session_id", String(255), primary_key=True),
    Column("repository", Text, nullable=False),
    Column("subdirectory", Text, nullable=False),
    Column("checkout", Text, nullable=False),
    Column("git_directory", Text, nullable=False),
)


def _git(
    workspace: Path, *args: str, optional: bool = False, config: tuple[str, ...] = ()
) -> str:
    command = [
        "git",
        "--no-pager",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "submodule.recurse=false",
    ]
    for entry in config:
        command.extend(("-c", entry))
    try:
        result = subprocess.run(
            [*command, *args],
            cwd=workspace,
            env={
                "PATH": os.environ.get("PATH", os.defpath),
                "LC_ALL": "C",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_ALLOW_PROTOCOL": "",
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError(
            "Git is unavailable or timed out preparing the session worktree"
        ) from None
    if result.returncode:
        if optional and result.returncode == 1:
            return ""
        raise ValueError("Git could not prepare the session worktree")
    return os.fsdecode(result.stdout.removesuffix(b"\n"))


def _git_path(workspace: Path, option: str) -> Path:
    return Path(
        _git(workspace, "rev-parse", "--path-format=absolute", option)
    ).resolve()


def _checkout_workspace(checkout: Path, subdirectory: Path) -> Path:
    workspace = checkout / subdirectory
    if not workspace.is_dir() or workspace.resolve() != workspace:
        raise ValueError(
            "session worktree does not contain the requested workspace directory"
        )
    return workspace


def _state_root(repo_root: Path) -> Path:
    state = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    root = Path(state).expanduser().resolve() / "harness2" / "worktrees"
    if root.resolve().is_relative_to(repo_root):
        raise ValueError("keep managed worktrees outside the original checkout")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.stat(follow_symlinks=False)
    if root.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("the managed worktree directory must be private")
    return root


def session_workspace(
    store: Store,
    session_id: str,
    workspace: Path,
    *,
    enabled: bool = False,
    start_from: Path | None = None,
) -> Path:
    """Restore a session checkout or create a detached worktree at the source HEAD."""
    session_id = label(session_id, "session ID")
    existing = inspect(store.engine).has_table(_worktrees.name)
    if not existing and not enabled:
        return workspace

    container = None
    checkout = None
    try:
        with store.write() as db:
            if not existing:
                db.execute(CreateTable(_worktrees, if_not_exists=True))
            session_record(db, session_id, lock=True)
            binding = (
                db.execute(
                    select(_worktrees).where(_worktrees.c.session_id == session_id)
                )
                .mappings()
                .first()
            )
            if binding is None and not enabled:
                return workspace

            original = _git_path(workspace, "--show-toplevel")
            repository = _git_path(workspace, "--git-common-dir")
            subdirectory = workspace.resolve().relative_to(original)
            if binding is not None:
                if (str(repository), str(subdirectory)) != (
                    binding["repository"],
                    binding["subdirectory"],
                ):
                    raise ValueError(
                        "resume the session from its original Git workspace"
                    )
                saved = Path(binding["checkout"])
                try:
                    unchanged = (
                        saved.is_dir()
                        and _git_path(saved, "--show-toplevel") == saved
                        and _git_path(saved, "--git-common-dir") == repository
                        and str(_git_path(saved, "--absolute-git-dir"))
                        == binding["git_directory"]
                    )
                except ValueError:
                    unchanged = False
                if not unchanged:
                    raise ValueError(
                        "the saved session worktree is missing or has changed"
                    )
                return _checkout_workspace(saved, subdirectory)

            source = start_from or workspace
            if _git_path(source, "--git-common-dir") != repository:
                raise ValueError(
                    "the worktree source must belong to the same Git repository"
                )
            head = _git(source, "rev-parse", "--verify", "HEAD^{commit}")
            filters = _git(
                source,
                "config",
                "--name-only",
                "--get-regexp",
                r"^filter\..*\.(smudge|process|required)$",
                optional=True,
            )
            safe_filters = tuple(
                f"{key}={'false' if key.endswith('.required') else ''}"
                for key in filters.splitlines()
            )
            root = _state_root(original)
            container = Path(mkdtemp(prefix="session-", dir=root))
            checkout = container / "checkout"
            _git(
                source,
                "worktree",
                "add",
                "--detach",
                "--",
                str(checkout),
                head,
                config=safe_filters,
            )
            resolved = _checkout_workspace(checkout, subdirectory)
            git_directory = _git_path(checkout, "--absolute-git-dir")
            db.execute(
                insert(_worktrees).values(
                    session_id=session_id,
                    repository=str(repository),
                    subdirectory=str(subdirectory),
                    checkout=str(checkout),
                    git_directory=str(git_directory),
                )
            )
        return resolved
    except BaseException:
        if container is not None:
            if checkout.is_dir():
                try:
                    _git(workspace, "worktree", "remove", "--", str(checkout))
                except ValueError:
                    pass
            try:
                container.rmdir()
            except OSError:
                pass
        raise
