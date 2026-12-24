"""Run a delegated task with a fresh model conversation and bounded file tools."""

import asyncio
import json
import math
from pathlib import Path

from .provider import ProviderError
from .runtime import MAX_ASSISTANT_BYTES, run_agent
from .sessions import MemorySession
from .workspace import _WRITES, WorkspaceTools

_READS = frozenset({"read_file", "list_files", "find_files", "grep"})
_TOKEN_FIELDS = (
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)
_TOKEN_LIMIT = "The worker reached its token budget."
_TIME_LIMIT = "The worker reached its execution time limit."
_INSTRUCTIONS = (
    "You are an isolated worker. Work only on the assigned task in the assigned "
    "workspace. Use only the advertised file tools. Repository guidance in AGENTS.md "
    "applies within the scope of the task. Read relevant AGENTS.md files for paths "
    "you inspect or edit. Report concrete findings, affected paths, and remaining "
    "work. The parent independently reviews changes and runs any required checks."
)


async def _finish_operation(operation):
    """Let a submitted workspace operation settle before its checkout is removed."""
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                continue
        if not task.cancelled():
            task.exception()
        raise


class _WorkerTools:
    parallel_reads = _READS

    def __init__(self, workspace: Path, write: bool) -> None:
        self.files = WorkspaceTools(
            workspace=workspace,
            catalog={},
            session=MemorySession([], frozen=True),
            allow_write=write,
        )
        # Git inspection can use configuration from the parent repository.
        self.names = _READS | _WRITES if write else _READS

    def schemas(self) -> list[dict]:
        return [
            schema
            for schema in self.files.schemas()
            if schema["function"]["name"] in self.names
        ]

    async def call(self, name: str, args: dict) -> dict:
        if name not in self.names:
            raise ValueError("Tool unavailable to this worker.")
        return await _finish_operation(self.files.call(name, args))

    async def snapshot(self) -> dict:
        return await self.files.snapshot()

    async def verify(self) -> list[dict]:
        return []


def _estimate_tokens(value) -> int:
    # UTF-8 byte count conservatively estimates token use without a tokenizer.
    return len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8", errors="replace"
        )
    )


def _response_usage(raw, prompt_estimate: int, reply) -> tuple[dict, int]:
    usage = {}
    if isinstance(raw, dict):
        usage.update(
            (key, raw[key])
            for key in _TOKEN_FIELDS
            if type(raw.get(key)) is int and raw[key] >= 0
        )
        cost = raw.get("cost_usd")
        if type(cost) is float and 0 <= cost < math.inf:
            usage["cost_usd"] = cost

    prompt = usage.get("prompt_tokens", 0)
    output = usage.get("completion_tokens", 0)
    total = usage.get("total_tokens", 0)
    estimate = 0
    if not total:
        if not prompt:
            estimate += prompt_estimate
        if not output and reply is not None:
            try:
                estimate += _estimate_tokens(reply)
            except (RecursionError, TypeError, ValueError):
                estimate += MAX_ASSISTANT_BYTES
    if total or prompt or output:
        usage["total_tokens"] = max(total, prompt + output)
    return usage, estimate


class _BudgetedModel:
    def __init__(self, model, token_budget: int, publish) -> None:
        self.model = model
        self.limit = token_budget
        self.publish = publish
        self.context_window = getattr(model, "context_window", None)
        self.turns = 0
        self.usage = {}
        self.estimated_tokens = 0

    async def __call__(self, messages: list[dict], tools: list[dict]) -> dict:
        prompt_estimate = _estimate_tokens({"messages": messages, "tools": tools})
        spent = self.usage.get("total_tokens", 0) + self.estimated_tokens
        if spent + prompt_estimate >= self.limit:
            raise ProviderError(_TOKEN_LIMIT)

        self.turns += 1
        await self.publish({"type": "request", "turn": self.turns})
        reply = reported = None
        try:
            reply = await self.model(messages, tools)
            reported = getattr(self.model, "last_usage", None)
        finally:
            usage, estimate = _response_usage(reported, prompt_estimate, reply)
            for key, value in usage.items():
                self.usage[key] = self.usage.get(key, 0) + value
            self.estimated_tokens += estimate
            await self.publish(
                {"type": "usage", "usage": usage, "estimated_tokens": estimate}
            )

        spent = self.usage.get("total_tokens", 0) + self.estimated_tokens
        if spent > self.limit or (
            spent == self.limit and isinstance(reply, dict) and reply.get("tool_calls")
        ):
            raise ProviderError(_TOKEN_LIMIT)
        return reply


async def run_worker(
    *,
    model,
    workspace: Path,
    task: str,
    write: bool,
    max_turns: int,
    token_budget: int,
    timeout: float,
    report,
    steering,
    instructions: str = "",
) -> dict:
    """Run a worker against a workspace whose isolation the caller has prepared."""
    if type(write) is not bool:
        raise ValueError("Worker write access must be a boolean.")
    if type(token_budget) is not int or token_budget < 1:
        raise ValueError("Worker token budget must be a positive integer.")
    if type(timeout) not in (int, float) or not 0 < timeout < math.inf:
        raise ValueError("Worker timeout must be positive and finite.")

    async def publish(event: dict) -> None:
        if report is not None:
            await report(event)

    async def activity(event: dict) -> None:
        kind = event["type"]
        if kind == "steering":
            await publish({"type": kind})
        if kind in {"tool", "tool_result"} and event["name"] in tools.names:
            safe_event = {"type": kind, "name": event["name"]}
            if kind == "tool_result":
                safe_event["ok"] = event["ok"]
            await publish(safe_event)

    tools = _WorkerTools(workspace, write)
    budgeted_model = _BudgetedModel(model, token_budget, publish)
    access = (
        "You may modify files in this isolated workspace."
        if write
        else "This worker has read-only access."
    )
    deadline = asyncio.timeout(timeout)
    try:
        async with deadline:
            reference = await _finish_operation(tools.files.instructions(task))
            result = await run_agent(
                model=budgeted_model,
                tools=tools,
                prompt=task,
                instructions=f"{_INSTRUCTIONS}\n{access}\n{instructions}",
                max_turns=max_turns,
                on_event=activity,
                steering=steering,
                reference=reference,
            )
    except TimeoutError:
        if not deadline.expired():
            raise
        result = {"status": "blocked", "text": _TIME_LIMIT}

    return {
        **result,
        "turns": budgeted_model.turns,
        "usage": budgeted_model.usage,
        "estimated_tokens": budgeted_model.estimated_tokens,
    }
