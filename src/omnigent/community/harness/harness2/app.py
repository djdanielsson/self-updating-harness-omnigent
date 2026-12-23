"""Serve Harness² turns through Omnigent's runner protocol."""

import asyncio
import json
import os
import re
from pathlib import Path
from uuid import uuid4

from omnigent.runtime.harnesses._executor_adapter import (
    _normalize_tool_schemas,
    _translate_input_to_messages,
)
from omnigent.runtime.harnesses._scaffold import HarnessApp, TurnContext
from omnigent.server.schemas import (
    CreateResponseRequest,
    ElicitationRequestParams,
    OutputItemDoneEvent,
    OutputTextDeltaEvent,
)

from harness2.config import load_catalog
from harness2.provider import ChatModel
from harness2.runtime import run_agent
from harness2.session_api import SessionAPI
from harness2.sessions import MemorySession
from harness2.workspace import WorkspaceTools

_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_ALLOW = "POLICY_ACTION_ALLOW"
_ASK = "POLICY_ACTION_ASK"
_MAX_TOOL_OUTPUT = 16_384


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def _text(content: str | list[dict]) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for block in content:
        if block.get("type") in {"input_image", "input_file", "input_audio"}:
            raise ValueError("Harness² accepts text messages and workspace paths.")
        if isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(parts)


def _messages(input_value: str | list[dict]) -> tuple[list[dict], str]:
    # The runner sends Responses items. Accept role-only messages from direct clients too.
    if isinstance(input_value, list):
        input_value = [
            {"type": "message", **item} if "role" in item else item
            for item in input_value
        ]
    messages = [
        {"role": message["role"], "content": _text(message["content"])}
        for message in _translate_input_to_messages(
            input_value,
            preserve_empty_initiating_message=True,
            preserve_content_blocks=True,
        )
        if message["role"] in {"user", "assistant", "system", "developer"}
    ]
    prompt = (
        messages.pop()["content"] if messages and messages[-1]["role"] == "user" else ""
    )
    return messages, prompt


async def _authorize(ctx: TurnContext, phase: str, data: dict, *, subject: str):
    if ctx.cancelled.is_set():
        raise asyncio.CancelledError
    verdict = await ctx.evaluate_policy(_new_id("poleval"), phase, data)
    if verdict.action == _ASK:
        reply = await ctx.elicit(
            _new_id("elicit"),
            ElicitationRequestParams(
                message=f"Approve {subject}?",
                phase=phase.removeprefix("PHASE_").lower(),
                content_preview=json.dumps(data, ensure_ascii=False)[:300],
                policy_name="Harness²",
            ),
        )
        return verdict, reply.action == "accept"
    return verdict, verdict.action == _ALLOW


def _emit_item(ctx: TurnContext, item: dict) -> None:
    ctx.emit(OutputItemDoneEvent(type="response.output_item.done", item=item))


class OmnigentTools:
    """Merge Harness² controls with the tool schemas and dispatcher of this turn."""

    def __init__(
        self,
        ctx: TurnContext,
        agent: str,
        workspace: WorkspaceTools,
        schemas: list[dict],
    ):
        self.ctx = ctx
        self.agent = agent
        self.workspace = workspace
        self.workspace_checks = bool(workspace.checks_enabled)
        self.local = {tool["function"]["name"]: tool for tool in workspace.schemas()}
        self.upstream = {
            tool["name"]: {
                "type": "function",
                "function": {
                    key: tool[key]
                    for key in ("name", "description", "parameters", "strict")
                    if key in tool
                },
            }
            for tool in _normalize_tool_schemas(schemas)
            if tool["name"] not in self.local
        }
        self.denials: dict[tuple[str, str], str] = {}

    def schemas(self) -> list[dict]:
        return [*self.upstream.values(), *self.local.values()]

    async def tool_policy(
        self, name: str, arguments: dict
    ) -> tuple[dict | None, str | None]:
        key = (name, json.dumps(arguments, sort_keys=True))
        if key in self.denials:
            return None, self.denials[key]
        verdict, allowed = await _authorize(
            self.ctx,
            "PHASE_TOOL_CALL",
            {"name": name, "arguments": arguments},
            subject=f"the {name} tool call",
        )
        reason = verdict.reason
        if allowed:
            data = verdict.data or {}
            transformed = data.get("arguments", arguments)
            if data.get("name", name) == name and isinstance(transformed, dict):
                return transformed, None
            reason = "Omnigent policy returned an unsupported tool transformation."
        denial = reason or "Omnigent policy denied this tool call."
        self.denials[key] = denial
        return None, denial

    async def snapshot(self) -> dict:
        return await self.workspace.snapshot()

    async def verify(self) -> list[dict]:
        # Automatic completion checks must honor the same policy as explicit runs.
        if self.workspace_checks:
            authorized, denial = await self.tool_policy("run_checks", {})
            if authorized != {}:
                raise ValueError(denial or "Unsupported check transformation.")
        return await self.workspace.verify()

    async def call(self, name: str, arguments: dict) -> dict:
        if name not in self.local and name not in self.upstream:
            return {"error": f"Unknown tool: {name}"}

        authorized, denial = await self.tool_policy(name, arguments)
        if authorized is None:
            return {"error": denial}
        call_id = _new_id("call")
        encoded = json.dumps(authorized)
        if name in self.upstream:
            output = await self.ctx.dispatch_tool(call_id, name, encoded, self.agent)
            try:
                result = json.loads(output)
            except (ValueError, TypeError, RecursionError):
                result = output[:_MAX_TOOL_OUTPUT]
            return result if isinstance(result, dict) else {"result": result}

        item = {
            "id": _new_id("fc"),
            "type": "function_call",
            "call_id": call_id,
            "name": name,
            "arguments": encoded,
            "agent": self.agent,
            "status": "in_progress",
        }
        _emit_item(self.ctx, item)
        result = await self.workspace.call(name, authorized)
        verdict, allowed = await _authorize(
            self.ctx,
            "PHASE_TOOL_RESULT",
            {"name": name, "arguments": authorized, "result": result},
            subject=f"the {name} tool result",
        )
        if not allowed:
            result = {
                "error": verdict.reason or "Omnigent policy withheld the tool result."
            }
        elif verdict.data and "result" in verdict.data:
            updated = verdict.data["result"]
            result = updated if isinstance(updated, dict) else {"result": updated}
        _emit_item(self.ctx, {**item, "status": "completed"})
        _emit_item(
            self.ctx,
            {
                "id": _new_id("fco"),
                "type": "function_call_output",
                "call_id": call_id,
                "output": json.dumps(result)[:_MAX_TOOL_OUTPUT],
                "status": "completed",
            },
        )
        return result


class Harness2App(HarnessApp):
    """One Omnigent worker retains only its own ephemeral baseline draft."""

    def __init__(self) -> None:
        super().__init__()
        self._session_id: str | None = None
        self._memory: MemorySession | None = None

    def _session(self, session_id: str, catalog: dict) -> SessionAPI | MemorySession:
        url = os.environ.get("H2_URL")
        token_file = os.environ.get("H2_TOKEN_FILE")
        bindings = os.environ.get("H2_BINDINGS_DIR")
        if not any((url, token_file, bindings)):
            if self._memory is None:
                self._memory = MemorySession(list(catalog))
            return self._memory
        if not url or bool(token_file) == bool(bindings):
            raise ValueError(
                "Set H2_URL and exactly one of H2_TOKEN_FILE or H2_BINDINGS_DIR."
            )
        path = Path(bindings) / f"{session_id}.token" if bindings else Path(token_file)
        try:
            with path.open(encoding="utf-8") as stream:
                token = stream.read(513).strip()
        except (OSError, UnicodeError):
            raise ValueError(
                "No readable Harness² controller grant for this session."
            ) from None
        return SessionAPI(
            url,
            token,
            allow_insecure_http=os.environ.get("H2_ALLOW_INSECURE_HTTP") == "1",
        )

    async def _drive(self, request: CreateResponseRequest, ctx: TurnContext) -> dict:
        session_id = ctx.session_id
        if not session_id or not _SESSION_ID.fullmatch(session_id):
            raise ValueError("Harness² requires a validated Omnigent session ID.")
        if self._session_id not in {None, session_id}:
            raise ValueError(
                "Harness² worker is bound to a different Omnigent session."
            )
        self._session_id = session_id

        base_url = os.environ.get("H2_BASE_URL")
        default_model = os.environ.get("H2_MODEL")
        if not base_url or not default_model:
            raise ValueError("Set H2_BASE_URL and H2_MODEL on the Omnigent runner.")
        selected = (
            request.model_override
            or os.environ.get("HARNESS_HARNESS2_MODEL")
            or default_model
        )
        allowed_models = {
            default_model,
            *os.environ.get("H2_ALLOWED_MODELS", "").split(),
        }
        if selected not in allowed_models:
            raise ValueError(
                "The selected model is outside the runner's Harness² model allowlist."
            )
        provider = ChatModel(
            base_url=base_url, model=selected, api_key=os.environ.get("H2_API_KEY")
        )

        workspace = Path(
            os.environ.get("HARNESS_HARNESS2_WORKSPACE")
            or os.environ.get("H2_WORKSPACE")
            or Path.cwd()
        )
        catalog_file = os.environ.get("H2_CATALOG")
        catalog = (
            await asyncio.to_thread(load_catalog, Path(catalog_file))
            if catalog_file
            else {}
        )
        if catalog and os.environ.get("HARNESS_HARNESS2_SANDBOXED") == "1":
            raise ValueError(
                "Harness² checks require a runner-isolated workspace without an inner Omnigent sandbox."
            )

        session = self._session(session_id, catalog)
        try:
            snapshot = await asyncio.to_thread(session.inspect)
            if (
                isinstance(session, SessionAPI)
                and snapshot.get("session_id") != session_id
            ):
                raise ValueError(
                    "Harness² controller grant belongs to another Omnigent session."
                )
            if set(snapshot["allowed_checks"]) != catalog.keys():
                raise ValueError("Harness² catalog does not match the bound session.")
            work = WorkspaceTools(
                workspace=workspace, catalog=catalog, session=session, files=False
            )
            tools = OmnigentTools(
                ctx, request.model or "harness2", work, request.tools or []
            )
            history, prompt = _messages(request.input)

            async def model(messages: list[dict], schemas: list[dict]) -> dict:
                verdict, allowed = await _authorize(
                    ctx,
                    "PHASE_LLM_REQUEST",
                    {
                        "model": selected,
                        "messages_count": len(messages),
                        "tools_count": len(schemas),
                        "system_prompt_preview": (request.instructions or "")[:200],
                        "last_user_message": prompt[:500],
                    },
                    subject=f"an inference request to {selected}",
                )
                if not allowed:
                    raise ValueError(
                        verdict.reason
                        or "Omnigent policy denied the inference request."
                    )
                response = await provider(messages, schemas)
                if usage := getattr(provider, "last_usage", None):
                    total = ctx.provider_usage or {"model": selected}
                    for key, source in (
                        ("input_tokens", "prompt_tokens"),
                        ("output_tokens", "completion_tokens"),
                        ("total_tokens", "total_tokens"),
                    ):
                        total[key] = total.get(key, 0) + usage.get(source, 0)
                    ctx.provider_usage = total
                verdict, allowed = await _authorize(
                    ctx,
                    "PHASE_LLM_RESPONSE",
                    {
                        "model": selected,
                        "text_preview": str(response.get("content") or "")[:500],
                        "tool_calls_count": len(response.get("tool_calls") or []),
                    },
                    subject=f"the inference response from {selected}",
                )
                if not allowed:
                    raise ValueError(
                        verdict.reason
                        or "Omnigent policy denied the inference response."
                    )
                return response

            async def progress(event: dict) -> None:
                if event["type"] == "checks" and event.get("receipts"):
                    call_id = _new_id("call")
                    _emit_item(
                        ctx,
                        {
                            "id": _new_id("fc"),
                            "type": "function_call",
                            "call_id": call_id,
                            "name": "harness2_verify",
                            "arguments": "{}",
                            "agent": request.model or "harness2",
                            "status": "completed",
                        },
                    )
                    _emit_item(
                        ctx,
                        {
                            "id": _new_id("fco"),
                            "type": "function_call_output",
                            "call_id": call_id,
                            "output": json.dumps(event["receipts"]),
                            "status": "completed",
                        },
                    )

            return await run_agent(
                model=model,
                tools=tools,
                prompt=prompt,
                instructions=request.instructions or "",
                history=history,
                on_event=progress,
            )
        finally:
            if isinstance(session, SessionAPI):
                session.close()

    async def run_turn(self, request: CreateResponseRequest, ctx: TurnContext) -> None:
        if ctx.cancelled.is_set():
            return
        task = asyncio.create_task(self._drive(request, ctx))
        interrupt = asyncio.create_task(ctx.cancelled.wait())
        try:
            await asyncio.wait({task, interrupt}, return_when=asyncio.FIRST_COMPLETED)
            if ctx.cancelled.is_set():
                return
            result = await task
        finally:
            for pending in (task, interrupt):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(task, interrupt, return_exceptions=True)
        text = result["text"]
        if text:
            ctx.emit(
                OutputTextDeltaEvent(type="response.output_text.delta", delta=text)
            )


def create_app():
    return Harness2App().build()
