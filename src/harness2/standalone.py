"""Direct model runs with one private session and no external agent process."""

import argparse
import json
import os
import sys
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from sqlalchemy.engine import URL, make_url

from .config import load_catalog, response_limit
from .provider_protocols import REASONING_EFFORTS
from .store import Store


def add_commands(commands) -> None:
    commands.add_parser(
        "demo", help="Exercise the real loop offline with scripted replies"
    )
    run = commands.add_parser(
        "run", help="Run a task directly against the configured model"
    )
    run.add_argument("prompt", help="Task to perform")
    run.add_argument(
        "--json",
        action="store_true",
        help="Print the result and session metadata as JSON",
    )
    _session_options(run)
    tui = commands.add_parser(
        "tui", help="Open the interactive terminal chat (default)"
    )
    tui.add_argument(
        "--no-stream", action="store_true", help="Wait for complete model responses"
    )
    tui.add_argument(
        "--profiles", type=Path, help="Trusted JSON provider profiles for /provider"
    )
    _session_options(tui)
    doctor = commands.add_parser(
        "doctor", help="Check local dependencies, model and workspace settings"
    )
    doctor.add_argument(
        "--online", action="store_true", help="Also query the configured model catalog"
    )
    doctor.add_argument("--workspace", type=Path, default=Path.cwd())
    doctor.add_argument("--catalog", type=Path)


def _positive(value):
    n = int(value)
    if not 1 <= n <= 2**31 - 1:
        raise argparse.ArgumentTypeError("specify a positive 32-bit integer")
    return n


def _session_options(run):
    run.add_argument(
        "--workers",
        type=int,
        choices=range(9),
        default=0,
        help="Isolated workers available to the model per prompt (default 0)",
    )
    run.add_argument(
        "--worker-tokens",
        type=_positive,
        default=64000,
        help="Worker token budget (default 64000)",
    )
    run.add_argument(
        "--worker-turns",
        type=_positive,
        default=12,
        choices=range(1, 61),
        metavar="1..60",
        help="Worker model call limit (default 12)",
    )
    run.add_argument(
        "--worker-timeout",
        dest="worker_seconds",
        type=_positive,
        default=300,
        help="Worker runtime in seconds (default 300)",
    )
    run.add_argument(
        "--shell",
        action="store_true",
        help="Offer per-command interactive Bash approval (requires --write)",
    )
    run.add_argument(
        "--ask", action="store_true", help="Request approval for every file mutation"
    )
    run.add_argument(
        "--image",
        type=Path,
        help="Attach a user-selected PNG or JPEG to the next prompt",
    )
    run.add_argument(
        "--extensions", type=Path, help="Operator-owned JSON extension configuration"
    )
    run.add_argument(
        "--subagents",
        type=int,
        choices=range(9),
        default=0,
        help="Read-only research tasks allowed per prompt",
    )
    run.add_argument(
        "--learning-budget",
        type=json.loads,
        help="Patch count or JSON scope limits for a fresh session",
    )
    run.add_argument(
        "--auto-rollback",
        action="store_true",
        help="Revert a new rule on repeated failure, keeping the task blocked",
    )
    run.add_argument(
        "--worktree",
        action="store_true",
        help="Use a separate Git worktree for each fresh session",
    )
    run.add_argument("--workspace", type=Path, default=Path.cwd())
    run.add_argument(
        "--project",
        help="App key shared across worktrees (default: workspace-specific)",
    )
    run.add_argument("--model", help="Model ID (or H2_MODEL)")
    run.add_argument(
        "--reasoning-effort",
        choices=REASONING_EFFORTS,
        help="Thinking level for the model (or H2_REASONING_EFFORT)",
    )
    run.add_argument(
        "--base-url",
        default=os.getenv("H2_BASE_URL"),
        help="API root including /v1 (or H2_BASE_URL)",
    )
    run.add_argument(
        "--write",
        action="store_true",
        help="Permit model-requested file edits and creation",
    )
    run.add_argument(
        "--catalog", type=Path, help="Trusted JSON file of approved checks to execute"
    )
    run.add_argument(
        "--auto-compact",
        action="store_true",
        help="Summarize older chat near the context limit (extra model requests)",
    )
    run.add_argument(
        "--max-turns", type=int, help="Override the model response budget per request"
    )
    identity = run.add_mutually_exclusive_group()
    identity.add_argument("--session", help="Name a fresh session (default: generated)")
    identity.add_argument(
        "--resume",
        help="Continue a saved conversation with its pinned harness and draft",
    )
    mode = run.add_mutually_exclusive_group()
    mode.add_argument(
        "--clean",
        action="store_true",
        help="Start at baseline, ignoring the app default",
    )
    mode.add_argument("--version", help="Start from a named saved version or digest")
    run.add_argument(
        "--frozen", action="store_true", help="Disable harness updates for this session"
    )


def default_database() -> str:
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    directory = root.expanduser().resolve() / "harness2"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return str(URL.create("sqlite", database=str(directory / "state.sqlite3")))


def bind_session(
    args: argparse.Namespace, store: Store, project: str, checks: list[str]
) -> dict:
    if args.resume is not None:
        if args.learning_budget is not None:
            raise ValueError("A resumed session retains its original learning budget")
        if args.clean or args.frozen or args.version is not None:
            raise ValueError(
                "--resume keeps the original starting mode and frozen setting"
            )
        previous = store.show(args.resume)
        if previous["project"] != project or previous["allowed_checks"] != checks:
            raise ValueError(
                "resume requires the same project and authorized check IDs"
            )
        return store.refresh(args.resume)
    mode = "clean" if args.clean else "saved" if args.version is not None else "project"
    return store.new(
        project,
        args.session if args.session is not None else uuid4().hex,
        checks,
        mode,
        args.version,
        args.frozen,
        learning_budget=args.learning_budget,
    )


def describe_event(event: dict) -> str:
    kind = event["type"]
    if kind == "tool":
        return f"Tool  {event['name']}"
    if kind == "checks":
        return "  ".join(
            f"{'PASS' if check['ok'] else 'FAIL'}  {check['name']}"
            for check in event["receipts"]
        )
    if kind == "diagnostics":
        return "\n".join(json.dumps(item["output"]) for item in event["items"])
    if kind == "rollback":
        return "Rolled back a failing proposed rule. Task still blocked."
    if kind == "repair":
        return "Retry after a failed check"
    return ""


def model_selection(
    args: argparse.Namespace,
    store: Store,
    grant: dict,
    *,
    environ: dict | None = None,
) -> tuple[str | None, str | None]:
    """Resolve the model and thinking level for a run.

    Explicit command-line values win, then a resumed session's saved
    selection, then the runner environment. A saved thinking level the
    current model or provider no longer supports falls back to the default.
    """
    from .models import thinking_levels

    env = os.environ if environ is None else environ
    saved = store.model_settings(grant["session_id"]) if args.resume else None
    model = args.model or (saved or {}).get("model") or env.get("H2_MODEL")
    effort = args.reasoning_effort
    if effort is None and saved is not None:
        effort = saved["reasoning_effort"]
        if effort is not None and effort not in thinking_levels(
            model or "", environ=env
        ):
            effort = None
    if effort is None:
        effort = env.get("H2_REASONING_EFFORT")
    return model, effort


def workspace_settings(args: argparse.Namespace) -> tuple[Path, dict, str]:
    if args.shell and not args.write:
        raise ValueError(
            "--shell requires --write. Shell commands have full runner account access."
        )
    args.max_turns = response_limit(args.max_turns)
    workspace = args.workspace.expanduser().resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError("workspace must be a directory")
    db = make_url(os.environ.get("H2_DATABASE_URL") or default_database())
    if db.get_backend_name() == "sqlite" and db.database:
        location = Path(db.database).resolve()
        if location.is_relative_to(workspace) and not location.is_relative_to(
            workspace / ".h2"
        ):
            raise ValueError(
                "keep the SQLite database outside the workspace or inside .h2/"
            )
    if args.catalog and args.write and args.catalog.resolve().is_relative_to(workspace):
        raise ValueError(
            "place the trusted check catalog outside the writable workspace"
        )
    catalog = load_catalog(args.catalog) if args.catalog else {}
    project = (
        args.project or "workspace-" + sha256(os.fsencode(workspace)).hexdigest()[:20]
    )
    return workspace, catalog, project


async def run_task(args: argparse.Namespace, store: Store) -> bool:
    from .coding import CodingTools, attach
    from .conversation import Conversation
    from .provider import ChatModel
    from .worktrees import session_workspace

    if not args.prompt.strip():
        raise ValueError("provide a task")
    if not args.base_url:
        raise ValueError(
            "set H2_BASE_URL and H2_MODEL, or run 'h2 demo' for the offline test"
        )
    if args.resume is None and not (args.model or os.getenv("H2_MODEL")):
        raise ValueError(
            "set H2_BASE_URL and H2_MODEL, or run 'h2 demo' for the offline test"
        )
    workspace, catalog, project = workspace_settings(args)
    grant = bind_session(args, store, project, sorted(catalog))
    workspace = session_workspace(
        store, grant["session_id"], workspace, enabled=args.worktree and not args.resume
    )
    model_id, effort = model_selection(args, store, grant)
    if not model_id:
        raise ValueError(
            "set H2_BASE_URL and H2_MODEL, or run 'h2 demo' for the offline test"
        )
    model = ChatModel(
        base_url=args.base_url,
        model=model_id,
        api_key=os.getenv("H2_API_KEY"),
        reasoning_effort=effort,
    )
    image = attach(args.image) if args.image else None
    if not args.json:
        print(
            f"Session {grant['session_id']}  |  {project}  |  {grant['version']}  |  {model_id}",
            file=sys.stderr,
        )

    async def report(event: dict):
        if not args.json and (message := describe_event(event)):
            print(message, file=sys.stderr)

    tools = CodingTools(args, store, grant, workspace, catalog)
    tools.model_id, tools.reasoning_effort = model_id, effort
    conversation = Conversation(store, grant)
    if args.auto_compact and conversation.needs_compaction(
        grant["spec"], tools.journal, model
    ):
        if not args.json:
            print("Compressing earlier conversation", file=sys.stderr)
        await conversation.compact(model)
    try:
        result = await tools.run(model, conversation, args.prompt, report, image=image)
    finally:
        await tools.workers.close()
        await tools.shell.close()
    final = await tools.snapshot()
    if tools.journal.data["usage"]:
        result["usage"] = tools.journal.data["usage"]
    if args.json:
        if tools.plan.items:
            result["todos"] = tools.plan.snapshot(bounded=False)
        print(
            json.dumps(
                {
                    **result,
                    **{
                        k: final[k]
                        for k in (
                            "session_id",
                            "project",
                            "mode",
                            "version",
                            "digest",
                            "frozen",
                            "draft_sequence",
                        )
                    },
                }
            )
        )
    else:
        print(result["text"])
        for job in result.get("workers", []):
            message = f"Worker {job['id']}  {job['status']}"
            if job["status"] == "review":
                message += f"  ·  h2 --write --project {project} --resume {grant['session_id']} then /review {job['id']}"
            print(message, file=sys.stderr)
        if result["status"] != "completed":
            print("Task blocked", file=sys.stderr)
        if grant["digest"] != final["digest"]:
            print(
                f"Harness changed. Review with h2 diff {grant['session_id']}",
                file=sys.stderr,
            )
    return result["status"] == "completed"
