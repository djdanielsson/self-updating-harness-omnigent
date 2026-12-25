"""Operator-only commands. Never include these actions in a model's tools."""

import argparse
import shlex
from uuid import uuid4

from . import worker_commands
from .models import is_model_allowed
from .planning import search
from .routes import diagnose
from .timeline import rewind_session

COMMANDS = {
    **worker_commands.COMMANDS,
    "/plan": "[on|off|TASK]   Toggle read-only planning or plan a task",
    "/todo": "[add TEXT|start N|done N|open N|edit N TEXT|remove N|clear]   Track progress",
    "/tasks": "Alias for /todo",
    "/search": "TEXT   Find prompts and answers across this project",
    "/timeline": "[BEFORE]   Browse turn numbers for forks and rewinds",
    "/fork": "[ID] [--at TURN] [--worktree]   Branch through a turn",
    "/rewind": "TURN   Keep through this turn and reverse later file edits",
    "/worktree": "Show the active checkout",
    "/provider": "[NAME]   Switch to a configured endpoint profile",
    "/fallback": "[MODEL|off]   Set a backup model at this endpoint",
    "/doctor": "[online]   Check configuration and optionally fetch the model catalog",
    "/permissions": "[revoke ID|all]   Review or revoke exact approvals",
    "/shell": "COMMAND   Run in a persistent Bash session",
    "/bg": "COMMAND   Start a background command",
    "/jobs": "List shell processes",
    "/log": "ID   Show recent shell output",
    "/stop": "ID   Stop a shell process",
}


async def shell_command(app, name, value):
    if not app.args.shell:
        raise ValueError("Launch with --write --shell to use Bash.")
    shell = app.tools.shell
    if name in {"/shell", "/bg"}:
        if app.tools.plan.enabled:
            raise ValueError("Use /plan off before running commands.")
        if not value:
            raise ValueError("Supply a Bash command.")
        if name == "/bg":
            result = await shell.call("shell_start", {"command": value})
            app.line(f"Background job {result['id']} started · /jobs")
            return
        if app.bash_id is None:
            app.bash_id = (await shell.call("shell_session_start", {}))["id"]
        try:
            result = await shell.call(
                "shell_session_run", {"id": app.bash_id, "command": value}
            )
        except (ValueError, RuntimeError):
            app.bash_id = None
            raise
        app.line(
            f"Shell {app.bash_id} · exit {result['exit_code']}",
            "success" if result["ok"] else "error",
        )
    elif name == "/jobs" and not value:
        jobs = (await shell.call("shell_list", {}))["processes"]
        app.line(
            "\n".join(
                f"{j['id']}  {j['kind']}  "
                + ("running" if j["running"] else f"exit {j['exit_code']}")
                + "  "
                + (j["command"] or "")
                for j in jobs
            )
            or "No jobs."
        )
    elif name == "/log" and value:
        app.line(
            (await shell.call("shell_output", {"id": value}))["output"] or "No output."
        )
    elif name == "/stop" and value:
        await shell.call("shell_stop", {"id": value})
        if value == app.bash_id:
            app.bash_id = None
        app.line(f"Stopped job {value}.")
    else:
        raise ValueError(f"Usage  {name} {COMMANDS[name]}")


def permissions(app, value):
    policy = app.tools.policy
    entries = policy.entries()
    if not value:
        app.line(
            "\n".join(f"{e['id'][:12]}  {e['scope']}  {e['action']}" for e in entries)
            or "No remembered permissions."
        )
        return
    op, _, key = value.partition(" ")
    matches = {e["id"] for e in entries if e["id"].startswith(key) or key == "all"}
    if op != "revoke" or (key != "all" and (len(key) < 12 or len(matches) != 1)):
        raise ValueError("Use /permissions revoke ID or /permissions revoke all.")
    count = sum(policy.revoke(i) for i in matches)
    app.line(f"Revoked {count} approvals.")


async def run_command(app, name, value):
    tools = app.tools
    chat = app.conversation
    if name in worker_commands.COMMANDS:
        return await worker_commands.command(app, name, value)
    if name == "/plan":
        enable = not tools.plan.enabled if not value else value != "off"
        if enable and (
            tools.shell.active or tools.workers.running or tools.gate.pending
        ):
            raise ValueError("Stop running jobs and finish pending verification first.")
        tools.plan.save(tools.plan.items, enabled=enable)
        app.line(tools.plan.render())
        if value not in ("", "on", "off"):
            await app.run_prompt(value)
    elif name in {"/tasks", "/todo"}:
        app.line(tools.plan.edit(value))
    elif name == "/search":
        app.line(search(app.store, app.project, value))
    elif name == "/timeline":
        page = app.store.chat(
            chat.session_id, before=int(value) if value else None, limit=30
        )
        app.line(
            "\n".join(
                f"{t['seq']}  " + " ".join(t["prompt"].split())[:120]
                for t in page["turns"]
            )
            or "No completed turns."
        )
    elif name == "/fork":
        args = shlex.split(value)
        opts = argparse.Namespace(**vars(app.args))
        opts.worktree = (
            opts.worktree or app.workspace != app.root_workspace or "--worktree" in args
        )
        args = [a for a in args if a != "--worktree"]
        through = None
        if "--at" in args:
            pos = args.index("--at")
            if pos + 1 >= len(args) or not args[pos + 1].isdecimal():
                raise ValueError("Use /fork [ID] --at TURN.")
            through = int(args[pos + 1])
            del args[pos : pos + 2]
        if len(args) > 1 or (args and args[0].startswith("--")):
            raise ValueError("Use /fork [ID] [--at TURN] [--worktree].")
        await app.branch(
            args[0] if args else uuid4().hex, through=through, options=opts
        )
    elif name == "/rewind":
        if not value.isdecimal() or int(value) > chat.count:
            raise ValueError(
                "Choose a completed turn from /timeline, or 0 for the beginning."
            )
        if tools.shell.active or tools.workers.running:
            raise ValueError("Stop running jobs before rewinding.")
        if not await app.approve(
            "rewind",
            {
                "keep_through": int(value),
                "current_turn": chat.count,
                "effect": "Delete later chat and reverse later file-tool edits. Shell changes and harness stay.",
            },
        ):
            app.line("Rewind cancelled.")
            return
        count = await rewind_session(
            app.store, tools.journal, tools.files, int(value), expected_count=chat.count
        )
        chat.reload()
        app.live_output.clear()
        app.prompts = [t["prompt"] for t in chat.turns]
        app.position = len(app.prompts)
        app.completion_paths = None
        await app.chat.remove_children()
        app.restore_chat()
        app.line(f"Kept through turn {value}. Reversed {count} file transactions.")
    elif name == "/worktree" and not value:
        app.line(str(app.workspace))
    elif name == "/permissions":
        permissions(app, value)
    elif name == "/provider":
        if value:
            app.switch_provider(value)
        app.line(
            f"Active  {app.route_name} · {app.provider} · {app.model_id or 'unset'}\nProfiles  "
            + ", ".join(["default", *app.profiles])
        )
    elif name == "/fallback":
        if value == "off":
            app.backup = None
        elif value:
            if not is_model_allowed(value, app.model_id) or value == app.model_id:
                raise ValueError("Choose a different allowed model at this endpoint.")
            app._make_model(value, None, stream=False)
            app.backup = value
        app.line("Fallback  " + (app.backup or "off"))
    elif name == "/doctor" and value in ("", "online"):
        lines = await diagnose(
            app.workspace,
            app.args.base_url,
            app.model_id,
            app.catalog,
            profile=app.profile,
            online=value == "online",
        )
        lines.append(
            f"State  {app.store.engine.dialect.name} · session {chat.session_id}"
        )
        app.line("\n".join(lines))
    elif name in {"/shell", "/jobs", "/bg", "/log", "/stop"}:
        await shell_command(app, name, value)
    else:
        raise ValueError(f"Usage  {name}  {COMMANDS[name]}")
