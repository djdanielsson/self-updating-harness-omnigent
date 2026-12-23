"""Shared standalone execution boundary for interactive and scripted coding tasks."""

import asyncio
import base64
import json
import os
import sys
from hashlib import sha256
from pathlib import Path

from sqlalchemy.engine import make_url

from . import engine
from .extensions import Extensions
from .journal import Journal
from .process import cancellable, execute
from .provider import ChatModel
from .runtime import run_agent
from .sessions import LocalSession
from .workspace import _WRITES, WorkspaceTools

_READ_ONLY = {
    "read_file",
    "list_files",
    "grep",
    "find_files",
    "git_log",
    "git_status",
    "git_diff",
}


def function(name, description, **params):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {k: {"type": v} for k, v in params.items()},
                "required": list(params),
                "additionalProperties": False,
            },
        },
    }


def attach(path):
    """Read only explicit operator-selected image paths, never model-supplied paths."""
    path = Path(path).expanduser()
    if not path.is_file():
        raise ValueError("Choose a regular image file.")
    with path.open("rb") as stream:
        raw = stream.read(4 * 1024 * 1024 + 1)
    mime = next(
        (
            mime
            for magic, mime in [
                (b"\x89PNG\r\n\x1a\n", "png"),
                (b"\xff\xd8\xff", "jpeg"),
            ]
            if raw.startswith(magic)
        ),
        None,
    )
    if not mime or len(raw) > 4 * 1024 * 1024:
        raise ValueError("Attach a PNG or JPEG up to 4 MiB.")
    uri = f"data:image/{mime};base64," + base64.b64encode(raw).decode("ascii")
    return {"type": "image_url", "image_url": {"url": uri}}


async def console_approval(name, args):
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        return False
    print(f"Allow {name}? {json.dumps(args, ensure_ascii=True)}", file=sys.stderr)
    print("Type yes to allow once: ", end="", file=sys.stderr, flush=True)
    return (await asyncio.to_thread(sys.stdin.readline)).strip() == "yes"


def checkpoint_directory(workspace, session_id):
    root = (
        Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
        .expanduser()
        .resolve()
        / "harness2"
    )
    db = os.getenv("H2_DATABASE_URL")
    if db:
        url = make_url(db)
        if url.get_backend_name() == "sqlite" and url.database:
            parent = Path(url.database).resolve().parent
            if not parent.is_relative_to(workspace):
                root = parent
    if root.is_relative_to(workspace):
        raise ValueError("Keep checkpoints outside the editable workspace.")
    key = sha256(json.dumps([db, session_id, str(workspace)]).encode()).hexdigest()
    return root / "checkpoints" / key


class Reader:
    """A subagent sees only read-only tools, never the parent model's conversation."""

    def __init__(self, parent):
        self.parent = parent

    def schemas(self):
        return [
            s
            for s in self.parent.files.schemas()
            if s["function"]["name"] in _READ_ONLY
        ]

    async def snapshot(self):
        spec = engine.baseline()
        return {
            "spec": spec,
            "digest": engine.digest(spec),
            "allowed_checks": [],
            "frozen": True,
        }

    async def call(self, name, args):
        if name not in _READ_ONLY:
            raise ValueError("Subagents can only inspect files.")
        return await self.parent.files.call(name, args)

    async def verify(self):
        return []


class CodingTools:
    parallel_reads = frozenset(_READ_ONLY | {"delegate"})
    show_diagnostics = True

    def __init__(
        self, args, store, grant, workspace, catalog, approve=console_approval
    ):
        self.args = args
        self.approve = approve
        self.workspace = workspace
        self.catalog = catalog
        self.files = WorkspaceTools(
            workspace=workspace,
            catalog=catalog,
            session=LocalSession(store, grant),
            allow_write=args.write,
            checkpoint_dir=checkpoint_directory(workspace, grant["session_id"])
            if args.write
            else None,
        )
        self.journal = Journal(store, grant)
        self.extensions = Extensions(args.extensions, workspace, approve)
        self.failed_hooks = set()
        self.model_id = args.model or os.getenv("H2_MODEL")
        self.reasoning_effort = getattr(args, "reasoning_effort", None) or os.getenv(
            "H2_REASONING_EFFORT"
        )
        self.delegated = 0

    async def snapshot(self):
        return await self.files.snapshot()

    def schemas(self):
        schemas = self.files.schemas()
        for item in schemas:
            if item["function"]["name"] == "propose_patch":
                item["function"]["description"] += (
                    " May also add_skills [{id,guidance}], add_workflows [{id,description,actions:[{check}]}],"
                    " add_hooks [{id,phase:'before'|'after',tool,actions:[{check}]}]. Only authorized check IDs."
                )
        schemas.extend(
            [
                function(
                    "use_skill", "Retrieve saved advisory guidance by ID.", id="string"
                ),
                function(
                    "run_workflow",
                    "Run a saved workflow of approved checks.",
                    id="string",
                ),
            ]
        )
        if self.args.shell:
            schemas.append(
                function(
                    "shell",
                    "Request explicit permission to run a Bash command in this checkout. 90s timeout. Returns combined output.",
                    command="string",
                )
            )
        if self.args.subagents:
            schemas.append(
                function(
                    "delegate",
                    "Delegate independent read-only research in this repository. Provide self-contained instructions.",
                    task="string",
                )
            )
        return [*schemas, *self.extensions.schemas()]

    async def checks(self, names):
        if not names:
            return []
        return await cancellable(
            engine.run_checks, names, self.catalog, self.workspace, include_output=True
        )

    async def verify(self):
        receipts = await self.files.verify()
        present = {r["name"] for r in receipts}
        for r in await self.checks(sorted(self.failed_hooks - present)):
            receipts.append({**r, "max_retries": 1})
        self.failed_hooks.difference_update(r["name"] for r in receipts if r["ok"])
        return receipts

    async def _hook(self, spec, name, phase, paths):
        names = engine.hook_plan(spec, name, phase, paths, set(self.catalog))
        results = await self.checks(names)
        self.failed_hooks.update(r["name"] for r in results if not r["ok"])
        return results

    async def _delegate(self, args):
        if (
            self.delegated >= self.args.subagents
            or set(args) != {"task"}
            or not isinstance(args["task"], str)
        ):
            raise ValueError("Invalid research task or subagent budget exhausted.")
        self.delegated += 1
        model = ChatModel(
            base_url=self.args.base_url,
            model=self.model_id,
            api_key=os.getenv("H2_API_KEY"),
            reasoning_effort=self.reasoning_effort,
        )

        async def record(event):
            if event["type"] == "usage":
                self.journal.usage(event["usage"])

        return await run_agent(
            model=model,
            tools=Reader(self),
            prompt=args["task"],
            max_turns=min(8, self.args.max_turns),
            instructions="Inspect the repository read-only and report evidence, paths and uncertainties.",
            on_event=record,
        )

    async def call(self, name, args):
        if name == "shell" and self.args.shell:
            command = args.get("command")
            if (
                set(args) != {"command"}
                or not isinstance(command, str)
                or not command.strip()
                or len(command) > 8192
                or "\0" in command
            ):
                raise ValueError("Expected a Bash command up to 8192 characters.")
            if not await self.approve(name, args):
                return {"error": "Permission denied."}
            code, output = await cancellable(
                execute,
                ["bash", "--noprofile", "--norc", "-c", command],
                self.workspace,
                90,
            )
            return {"exit_code": code, "output": output, "ok": code == 0}
        if name == "delegate" and self.args.subagents:
            return await self._delegate(args)
        if name.startswith("ext_"):
            return await self.extensions.call(name, args)
        if (
            name in _WRITES
            and (self.args.ask or name in {"delete_file", "move_file"})
            and not await self.approve(name, args)
        ):
            return {"error": "Permission denied."}
        spec = (await self.snapshot())["spec"]
        if name in ("use_skill", "run_workflow"):
            if set(args) != {"id"}:
                raise ValueError("Provide a single ID.")
            if name == "use_skill":
                return {
                    "guidance": engine.skill_guidance(
                        spec, args["id"], set(self.catalog)
                    )
                }
            checks = engine.workflow_plan(spec, args["id"], set(self.catalog))
            return {"receipts": await self.checks(checks)}
        if name not in engine.HOOK_TOOLS or not spec.get("hooks"):
            return await self.files.call(name, args)
        path = args.get("path", ".")
        paths = [] if path == "." else [path]
        before = await self._hook(spec, name, "before", paths)
        if any(not r["ok"] for r in before):
            return {"error": "Before-hook blocked this action.", "receipts": before}
        result = await self.files.call(name, args)
        after = await self._hook(spec, name, "after", paths)
        if before or after:
            result["hooks"] = before + after
        return result

    async def run(
        self,
        model,
        conversation,
        prompt,
        report,
        *,
        steering=None,
        recover=False,
        image=None,
    ):
        if self.journal.interrupted and recover:
            prompt = self.journal.data["prompt"]
        if not prompt.strip():
            raise ValueError("Enter a task.")
        self.delegated = 0
        context = await self.files.instructions(prompt)
        history = self.journal.context(conversation.turns, conversation.through)
        recovery = self.journal.start(prompt, conversation.count + 1, recover=recover)
        async with self.extensions:
            result = await run_agent(
                model=model,
                tools=self,
                prompt=prompt,
                history=history,
                reference=context,
                images=[image] if image else None,
                summary=conversation.summary,
                max_turns=self.args.max_turns,
                on_event=report,
                journal=self.journal,
                steering=steering,
                recovery=recovery,
                auto_rollback=self.args.auto_rollback,
            )
        self.journal.finish(result)
        if result["status"] == "completed":
            conversation.reload()
        return result
