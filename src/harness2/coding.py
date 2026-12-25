"""Shared standalone execution boundary for interactive and scripted coding tasks."""

import asyncio
import base64
import json
import os
import sys
from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path

from sqlalchemy.engine import make_url

from . import engine, worker_tools
from .config import response_limit
from .extensions import Extensions
from .hooks import HookGate, file_hooks
from .journal import Journal
from .permissions import PermissionPolicy
from .planning import Plan
from .process import cancellable
from .provider import ChatModel
from .runtime import run_agent
from .sessions import LocalSession
from .shell import SHELL_TOOLS, ShellManager, validate_shell_call
from .timeline import workspace_write_guard
from .todos import todo_schema
from .worker_pool import WorkerPool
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
MAX_IMAGE_BYTES = 4 * 1024 * 1024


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
        return attach_image(stream.read(MAX_IMAGE_BYTES + 1))


def attach_image(raw: bytes) -> dict:
    """Validate and encode an operator-selected file or clipboard image."""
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
    if not mime or len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("Attach a PNG or JPEG up to 4 MiB.")
    uri = f"data:image/{mime};base64," + base64.b64encode(raw).decode("ascii")
    return {"type": "image_url", "image_url": {"url": uri}}


async def console_approval(name, args):
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        return False
    if name == "merge_worker":
        args = dict(args)
        for line in args.pop("diff").split("\n"):
            print(json.dumps(line, ensure_ascii=True)[1:-1], file=sys.stderr)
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
    show_details = True

    def __init__(
        self, args, store, grant, workspace, catalog, approve=console_approval
    ):
        self.show_details = approve is not console_approval
        self.args = args
        self.max_turns = response_limit(args.max_turns)
        self.approve = approve
        self.workspace = workspace
        self.catalog = catalog
        self.files = WorkspaceTools(
            workspace=workspace,
            catalog=catalog,
            session=LocalSession(store, grant),
            allow_write=args.write,
            checkpoint_dir=checkpoint_directory(workspace, grant["session_id"]),
            write_guard=lambda: workspace_write_guard(store, grant),
        )
        self.journal = Journal(store, grant)
        self.policy = PermissionPolicy(workspace)
        self.shell = ShellManager(workspace)
        self.plan = Plan(store, grant)
        self.model_factory = None
        self.extensions = Extensions(args.extensions, workspace, self.request)
        self.gate = HookGate(self.journal.pending_hooks, self.journal.save_hooks)
        self.model_id = args.model or os.getenv("H2_MODEL")
        self.reasoning_effort = getattr(args, "reasoning_effort", None) or os.getenv(
            "H2_REASONING_EFFORT"
        )
        self.delegated = 0
        self.workers = WorkerPool(self)

    async def snapshot(self):
        return await self.files.snapshot()

    def rememberable(self, name):
        return name in _WRITES or self.shell.rememberable(name)

    async def request(self, name, args):
        return await self.policy.approve(
            name,
            args,
            self.approve,
            rememberable=self.rememberable(name)
            and self.approve is not console_approval,
        )

    def schemas(self):
        if self.plan.enabled:
            return [*Reader(self).schemas(), self.plan.schema(), todo_schema()]
        schemas = [*self.files.schemas(), todo_schema()]
        if self.plan.items:
            schemas.append(self.plan.schema())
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
            schemas.extend(
                function(name, description, **params)
                for name, (description, params) in SHELL_TOOLS.items()
            )
        if self.args.subagents:
            schemas.append(
                function(
                    "delegate",
                    "Delegate independent read-only research in this repository. Provide self-contained instructions.",
                    task="string",
                )
            )
        return [
            *schemas,
            *worker_tools.schemas(self.workers),
            *self.extensions.schemas(),
        ]

    async def checks(self, names):
        if not names:
            return []
        return await cancellable(
            engine.run_checks, names, self.catalog, self.workspace, include_output=True
        )

    async def verify(self):
        if self.plan.enabled:
            return []
        return await self.gate.verify(await self.files.verify(), self.checks)

    async def _delegate(self, args):
        if (
            self.delegated >= self.args.subagents
            or set(args) != {"task"}
            or not isinstance(args["task"], str)
        ):
            raise ValueError("Invalid research task or subagent budget exhausted.")
        self.delegated += 1
        model = (
            self.model_factory()
            if self.model_factory
            else ChatModel(
                base_url=self.args.base_url,
                model=self.model_id,
                api_key=os.getenv("H2_API_KEY"),
                reasoning_effort=self.reasoning_effort,
            )
        )

        async def record(event):
            if event["type"] == "usage":
                self.journal.usage(event["usage"], update_context=False)

        return await run_agent(
            model=model,
            tools=Reader(self),
            prompt=args["task"],
            max_turns=min(8, self.max_turns) if self.max_turns is not None else 8,
            instructions="Inspect the repository read-only and report evidence, paths and uncertainties.",
            on_event=record,
        )

    async def call(self, name, args):
        if name == "todo":
            return self.plan.todo(args)
        if name == "update_plan" and (self.plan.enabled or self.plan.items):
            return self.plan.update(args)
        if self.plan.enabled:
            return await Reader(self).call(name, args)
        if name in SHELL_TOOLS and self.args.shell:
            validate_shell_call(name, args)
            if self.shell.approval_required(name) and not await self.request(
                name, args
            ):
                return {"error": "Permission denied."}
            return await self.shell.call(name, args)
        if name == "delegate" and self.args.subagents:
            return await self._delegate(args)
        if self.workers.allowance and name in worker_tools.NAMES:
            return await worker_tools.dispatch(self.workers, name, args)
        if name.startswith("ext_"):
            return await self.extensions.call(name, args)
        if (
            name in _WRITES
            and (self.args.ask or name in {"delete_file", "move_file"})
            and not await self.request(name, args)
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
        before, after = file_hooks(spec, name, args, self.catalog, self.workspace)
        return await self.gate.around(
            before, after, self.checks, lambda: self.files.call(name, args)
        )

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
        self.workers.delegated.clear()
        self.workers.observed.clear()
        self.workers.reviewed.clear()
        context = await self.files.instructions(prompt)
        history = self.journal.context(conversation.turns, conversation.through)
        if self.plan.enabled and self.gate.pending:
            raise ValueError(
                "Resolve outstanding checks in coding mode before planning."
            )
        if recover and self.journal.data.get("planning", False) != self.plan.enabled:
            raise ValueError("Recover in the original mode. Use /plan on or /plan off.")
        self.files.begin_turn(conversation.count + 1)
        try:
            recovery = self.journal.start(
                prompt,
                conversation.count + 1,
                recover=recover,
                workspace=str(self.workspace),
                planning=self.plan.enabled,
            )
            self.journal.data["model"] = self.model_id
            async with nullcontext() if self.plan.enabled else self.extensions:
                result = await run_agent(
                    model=model,
                    tools=self,
                    prompt=prompt,
                    history=history,
                    reference=lambda: "\n".join(
                        filter(None, [self.plan.context(), context])
                    ),
                    instructions="Read-only plan mode. Inspect and use update_plan to prepare a checklist. No implementation or verification."
                    if self.plan.enabled
                    else "",
                    images=[image] if image else None,
                    summary=conversation.summary,
                    max_turns=self.max_turns,
                    on_event=report,
                    journal=self.journal,
                    steering=steering,
                    recovery=recovery,
                    auto_rollback=self.args.auto_rollback,
                    before_finish=(lambda: worker_tools.collect(self.workers))
                    if self.workers.allowance
                    else None,
                )
        finally:
            self.files.end_turn()
            await self.workers.close(delegated_only=True)
        if self.workers.delegated:
            result["workers"] = [
                worker_tools.report(self.workers.get(key))
                for key in sorted(self.workers.delegated)
            ]
        self.journal.finish(result)
        if result["status"] == "completed":
            conversation.reload()
        return result
