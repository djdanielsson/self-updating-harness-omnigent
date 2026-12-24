"""Run Harness² directly and manage saved harness revisions."""

import argparse
import asyncio
import difflib
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from .config import load_catalog
from .store import Store


def write_capability(path: Path, issue: Callable[[], dict]) -> dict:
    # Exclusive creation avoids overwriting a live token or following a symlink.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            snapshot = issue()
            token = snapshot.pop("token")
            stream.write(f"{token}\n")
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return snapshot


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="h2", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    from .standalone import add_commands

    add_commands(commands)
    new = commands.add_parser("new", help="Bind a newly provisioned Omnigent session")
    new.add_argument("project")
    new.add_argument("--session", required=True, metavar="ID")
    new.add_argument("--catalog", type=Path, required=True)
    new.add_argument("--token-file", type=Path, required=True)
    modes = new.add_mutually_exclusive_group()
    modes.add_argument("--clean", action="store_true")
    modes.add_argument("--version", metavar="NAME")
    new.add_argument("--frozen", action="store_true")

    for command, help_text in (
        ("show", "Inspect the pin and current draft"),
        ("diff", "Show the draft changes against the pinned revision"),
        ("revoke", "Revoke the current runner capability"),
    ):
        commands.add_parser(command, help=help_text).add_argument("session")

    resume = commands.add_parser(
        "resume", help="Inspect the existing binding or rotate its runner token"
    )
    resume.add_argument("session")
    resume.add_argument("--token-file", type=Path)

    save = commands.add_parser(
        "save", help="Save a named revision of the current draft"
    )
    save.add_argument("session")
    save.add_argument("--as", dest="name", required=True)
    save.add_argument("--expect", dest="digest", metavar="DIGEST", required=True)

    commands.add_parser(
        "head", help="Show the project default and its generation"
    ).add_argument("project")
    commands.add_parser("list", help="List saved versions for a project").add_argument(
        "project"
    )
    commands.add_parser(
        "sessions", help="List saved conversations for a project"
    ).add_argument("project")
    for command, help_text in (
        ("promote", "Set a reviewed version as the project default"),
        ("restore", "Restore a previous version or baseline as the project default"),
    ):
        update = commands.add_parser(command, help=help_text)
        update.add_argument("project")
        update.add_argument("name")
        update.add_argument(
            "--expect", dest="generation", metavar="GENERATION", type=int, required=True
        )

    serve = commands.add_parser(
        "serve", help="Serve session-capability requests from runners"
    )
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8787)
    return parser


def draft_diff(snapshot: dict) -> str:
    pinned = json.dumps(snapshot["base_spec"], indent=2, sort_keys=True) + "\n"
    draft = json.dumps(snapshot["spec"], indent=2, sort_keys=True) + "\n"
    diff = difflib.unified_diff(
        pinned.splitlines(keepends=True),
        draft.splitlines(keepends=True),
        fromfile="pin",
        tofile="draft",
    )
    return "".join(diff)


def run_command(args: argparse.Namespace, store: "Store") -> dict | list | str | None:
    match args.command:
        case "new":
            checks = sorted(load_catalog(args.catalog))
            mode = "project"
            if args.clean:
                mode = "clean"
            elif args.version is not None:
                mode = "saved"
            return write_capability(
                args.token_file,
                lambda: store.new(
                    args.project, args.session, checks, mode, args.version, args.frozen
                ),
            )
        case "show":
            return store.show(args.session)
        case "diff":
            snapshot = store.show(args.session)
            return draft_diff(snapshot)
        case "revoke":
            return store.revoke(args.session)
        case "resume":
            if args.token_file is not None:
                return write_capability(
                    args.token_file, lambda: store.refresh(args.session)
                )
            return store.show(args.session)
        case "save":
            return store.save(args.session, args.name, args.digest)
        case "head":
            return store.head(args.project)
        case "sessions":
            return store.chats(args.project)
        case "list":
            return store.versions(args.project)
        case "promote" | "restore":
            return store.promote(args.project, args.name, args.generation)
        case "serve":
            try:
                import uvicorn

                from .server import create_app
            except ImportError:
                raise ValueError(
                    "install harness2-omnigent[controller] to serve HTTP"
                ) from None

            uvicorn.run(
                create_app(store), host=args.host, port=args.port, access_log=False
            )
    return None


def main() -> None:
    parser = make_parser()
    terminal = sys.stdin.isatty() and sys.stdout.isatty()
    argv = sys.argv[1:]
    if terminal and (not argv or (argv[0].startswith("--") and argv[0] != "--help")):
        argv.insert(0, "tui")
    args = parser.parse_args(argv)
    if args.command == "tui" and not terminal:
        parser.error("the TUI needs an interactive terminal. Use h2 run for scripts")
    from .standalone import default_database, run_task

    database_url = os.environ.get("H2_DATABASE_URL")
    try:
        if args.command == "doctor":
            from .routes import diagnose

            lines = asyncio.run(
                diagnose(
                    args.workspace.resolve(strict=True),
                    os.getenv("H2_BASE_URL"),
                    os.getenv("H2_MODEL"),
                    load_catalog(args.catalog) if args.catalog else {},
                    online=args.online,
                )
            )
            print("\n".join(lines))
            return
        if args.command == "demo":
            from .demo import demonstrate

            asyncio.run(demonstrate())
            return
        store = Store(database_url or default_database())
        try:
            if args.command == "tui":
                from .tui import HarnessApp

                HarnessApp(args, store).run()
                return
            if args.command == "run":
                if not asyncio.run(run_task(args, store)):
                    parser.exit(1)
                return
            result = run_command(args, store)
        finally:
            store.close()
    except SQLAlchemyError:
        parser.exit(1, "h2: database operation failed\n")
    except KeyboardInterrupt:
        parser.exit(130, "h2: interrupted\n")
    except (ValueError, OSError, RuntimeError) as exc:
        parser.exit(1, f"h2: {exc}\n")
    if isinstance(result, str):
        print(result, end="")
    elif result is not None:
        print(json.dumps(result, indent=2, sort_keys=True))


def companion_main() -> None:
    try:
        from .companion import main as start
    except ModuleNotFoundError as exc:
        if exc.name != "mcp":
            raise
        raise SystemExit("Install harness2-omnigent[companion] to run h2-mcp") from None
    start()
