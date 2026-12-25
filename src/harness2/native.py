"""Bridge the Rust turn loop to Python's provider, tools, and session services."""

import asyncio
import json
import os
import shutil

from .provider import ProviderError
from .runtime import (
    MAX_CONTEXT_BYTES,
    _assistant,
    _dispatch,
    _history_groups,
    _initial_messages,
    _json,
    _receipts,
    _result,
    _settings,
    _tool_output,
)

PROTOCOL_VERSION = 1
FRAME_LIMIT = 16 * 1024 * 1024


async def read_frame(stream):
    data = await stream.readline()
    if not data:
        return None
    if len(data) > FRAME_LIMIT or not data.endswith(b"\n"):
        raise ValueError("Incomplete or oversized native protocol frame.")
    value = json.loads(data)
    if not isinstance(value, dict):
        raise TypeError("Invalid native protocol frame.")
    return value


async def write_frame(stream, value):
    data = _json(value).encode() + b"\n"
    if len(data) > FRAME_LIMIT:
        raise ValueError("Native protocol frame exceeds its size limit.")
    stream.write(data)
    await stream.drain()


class TurnHost:
    def __init__(
        self,
        *,
        model,
        tools,
        instructions,
        max_turns,
        summary,
        reference,
        journal,
        on_event,
        steering,
        before_finish,
        auto_rollback,
    ):
        self.model = model
        self.tools = tools
        self.instructions = instructions
        self.max_turns = max_turns
        self.summary = summary
        self.reference = reference
        self.journal = journal
        self.on_event = on_event
        self.steering = steering
        self.before_finish = before_finish
        self.auto_rollback = auto_rollback
        self.schemas = tools.schemas()
        self.names = {schema["function"]["name"] for schema in self.schemas}
        self.initial = None

    async def event(self, event):
        if self.on_event is not None:
            await self.on_event(event)

    def steer(self):
        text = self.steering() if self.steering else None
        if text and self.journal:
            self.journal.steer(text)
        return text or None

    async def prepare(self, params):
        try:
            self.snapshot = await self.tools.snapshot()
            digest, self.allowed, guidance, limit, planning, frozen = _settings(
                self.snapshot
            )
        except Exception:  # noqa: BLE001 - sanitize provider and tool failures.
            return {"error": "Harness² could not load the active session policy."}
        if self.initial is None:
            self.initial = self.snapshot
        plan_first = planning == "plan_first"
        initial = _initial_messages(
            instructions=self.instructions,
            digest=digest,
            allowed=self.allowed,
            frozen=frozen,
            turn=params["turn"],
            max_turns=self.max_turns,
            pending_summary=params["pending"],
            planning_turn=plan_first and not params["planned"],
            reference=self.reference() if callable(self.reference) else self.reference,
            failures=self.journal.data.get("failures") if self.journal else None,
            diagnostics=params["diagnostics"],
            spec=self.snapshot["spec"],
            guidance=guidance,
            summary=self.summary,
        )
        return {
            "digest": digest,
            "limit": limit,
            "plan_first": plan_first,
            "initial": initial,
        }

    async def infer(self, params):
        await self.event({"type": "request", "turn": params["turn"]})
        try:
            reply = await self.model(params["messages"], params["schemas"])
        except ProviderError as error:
            return {"error": str(error)}
        except Exception:  # noqa: BLE001 - sanitize provider failures.
            return {"error": "Inference model request failed."}
        usage = getattr(self.model, "last_usage", None)
        if isinstance(usage, dict) and usage:
            if self.journal:
                self.journal.usage(usage)
            await self.event({"type": "usage", "usage": dict(usage)})
        if text := self.steer():
            return {"steered": text}
        try:
            return {"assistant": _assistant(reply)}
        except ValueError as error:
            return {"error": str(error)}

    async def invoke(self, call):
        record = self.journal.before(call) if self.journal else None
        result = await _dispatch(call, self.tools, self.names, self.allowed, self.event)
        content = _tool_output(result)
        if self.journal:
            self.journal.after(record, content)
        return {"role": "tool", "tool_call_id": call["id"], "content": content}

    async def dispatch(self, calls):
        parallel = getattr(self.tools, "parallel_reads", frozenset())
        if (
            len(calls) > 1
            and not self.snapshot["spec"].get("hooks")
            and all(call["function"]["name"] in parallel for call in calls)
        ):
            async with asyncio.TaskGroup() as group:
                tasks = [group.create_task(self.invoke(call)) for call in calls]
            return {"outputs": [task.result() for task in tasks]}
        outputs = []
        for index, call in enumerate(calls):
            if outputs and (text := self.steer()):
                outputs.extend(
                    {
                        "role": "tool",
                        "tool_call_id": skipped["id"],
                        "content": _json({"error": "Skipped after user correction."}),
                    }
                    for skipped in calls[index:]
                )
                return {"outputs": outputs, "steered": text}
            outputs.append(await self.invoke(call))
        return {"outputs": outputs}

    async def verify(self):
        try:
            raw_receipts = await self.tools.verify()
            receipts = _receipts(raw_receipts, self.allowed)
            diagnostics = [
                {"check": r["name"], "output": r["output"][:4096]}
                for r in raw_receipts
                if not r["ok"] and isinstance(r.get("output"), str)
            ]
        except Exception:  # noqa: BLE001 - sanitize check failures.
            return {"error": "Harness² could not verify completion checks."}
        await self.event({"type": "checks", "receipts": receipts})
        if self.journal:
            self.journal.checks(receipts)
        if diagnostics and getattr(self.tools, "show_diagnostics", False) is True:
            await self.event({"type": "diagnostics", "items": diagnostics})
        return {"receipts": receipts, "diagnostics": diagnostics}

    async def rollback(self, failed):
        initial = self.initial
        current = self.snapshot
        if (
            not self.auto_rollback
            or current.get("frozen", False)
            or current["digest"] == initial["digest"]
            or current.get("draft_sequence", 0) != initial.get("draft_sequence", 0) + 1
        ):
            return
        original = {
            action["check"]
            for rule in initial["spec"]["rules"]
            for action in rule["actions"]
        }
        if original.issuperset(failed):
            return
        try:
            restored = await self.tools.call(
                "revert", {"expected_digest": current["digest"]}
            )
        except ValueError:
            return
        if restored.get("digest") == initial["digest"]:
            await self.event({"type": "rollback", "digest": restored["digest"]})

    async def request(self, method, params):
        match method:
            case "prepare":
                return await self.prepare(params)
            case "infer":
                return await self.infer(params)
            case "tools":
                return await self.dispatch(params)
            case "verify":
                return await self.verify()
            case "steer":
                return self.steer()
            case "event":
                return await self.event(params)
            case "before_finish":
                return await self.before_finish() if self.before_finish else None
            case "rollback":
                return await self.rollback(params)
            case _:
                raise ValueError("Unknown native runtime request.")


async def run_native(binary, *, prompt, history, recovery, images, **kwargs):
    executable = shutil.which(binary)
    if not executable:
        raise ValueError(
            "H2_NATIVE_CORE does not name an executable. Build h2-native first."
        )
    host = TurnHost(**kwargs)
    window = getattr(host.model, "context_window", None)
    budget = (
        min(MAX_CONTEXT_BYTES, window * 3)
        if type(window) is int and window > 0
        else MAX_CONTEXT_BYTES
    )
    # The loop has no credentials or outbound network dependency. The host
    # resolves routes, enforces policy, invokes authorized tools and journals I/O.
    process = await asyncio.create_subprocess_exec(
        os.path.abspath(executable),
        "core",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=FRAME_LIMIT,
        env={},
    )
    try:
        await write_frame(
            process.stdin,
            {
                "version": PROTOCOL_VERSION,
                "turn": {
                    "prompt": {"role": "user", "content": prompt},
                    "history": _history_groups(history),
                    "recovery": _history_groups(recovery),
                    "schemas": host.schemas,
                    "images": images or [],
                    "max_turns": host.max_turns,
                    "budget_bytes": budget,
                },
            },
        )
        while frame := await read_frame(process.stdout):
            if "result" in frame:
                result = frame["result"]
                if (
                    isinstance(result, dict)
                    and result.get("status") in {"completed", "blocked"}
                    and isinstance(result.get("text"), str)
                    and type(result.get("turns")) is int
                    and result["turns"] >= 0
                    and (host.max_turns is None or result["turns"] <= host.max_turns)
                ):
                    return result
                break
            value = await host.request(frame.get("method"), frame.get("params"))
            await write_frame(process.stdin, {"value": value})
        return _result(
            "blocked", "The Rust runtime disconnected before completing the turn.", 0
        )
    except (OSError, TypeError, ValueError):
        return _result("blocked", "The Rust runtime could not complete the turn.", 0)
    finally:
        process.stdin.close()
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()
