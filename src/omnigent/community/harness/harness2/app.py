"""Serve Harness² turns through Omnigent's runner protocol."""

import asyncio
import base64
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
    InjectionConsumedEvent,
    OutputItemDoneEvent,
    OutputTextDeltaEvent,
)

from harness2 import engine
from harness2.config import load_catalog, response_limit
from harness2.hooks import HookGate, file_hooks
from harness2.omnigent_commands import command_result
from harness2.process import cancellable
from harness2.provider import ChatModel, ProviderError
from harness2.runtime import (
    MAX_ASSISTANT_BYTES,
    MAX_TOOL_ARGUMENT_BYTES,
    run_agent,
)
from harness2.session_api import SessionAPI
from harness2.sessions import MemorySession
from harness2.todos import TodoList, todo_schema
from harness2.workspace import WorkspaceTools

_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_ALLOW = "POLICY_ACTION_ALLOW"
_ASK = "POLICY_ACTION_ASK"
_MAX_TOOL_OUTPUT = 16_384
_MAX_IMAGE_BYTES = 5 * 1024 * 1024
_IMAGE_DATA_URL = re.compile(r"data:image/(?:png|jpeg|gif|webp);base64,")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def _content(
    content: str | list[dict], *, fresh: bool = False
) -> tuple[str, list[dict]]:
    if isinstance(content, str):
        return content, []
    parts, images = [], []
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "input_image" and fresh:
            url = block.get("image_url")
            if not isinstance(url, str):
                raise ValueError("Harness² requires a resolved image URL.")
            if prefix := _IMAGE_DATA_URL.match(url):
                encoded = url[prefix.end() :]
                if len(encoded) > (_MAX_IMAGE_BYTES + 2) // 3 * 4:
                    raise ValueError("Harness² image exceeds the 5 MiB limit.")
                try:
                    raw = base64.b64decode(encoded, validate=True)
                except (ValueError, TypeError):
                    raise ValueError("Harness² received invalid image data.") from None
                if not 0 < len(raw) <= _MAX_IMAGE_BYTES:
                    raise ValueError(
                        "Harness² image must contain up to 5 MiB of image data."
                    )
            elif not url.startswith("https://") or len(url) > 8192:
                raise ValueError("Harness² requires an HTTPS image URL or image data.")
            image = {"url": url}
            if block.get("detail") in ("auto", "low", "high"):
                image["detail"] = block["detail"]
            images.append({"type": "image_url", "image_url": image})
            if len(images) > 4:
                raise ValueError("Harness² accepts up to four images per request.")
        elif kind in {"input_file", "input_audio"} and fresh:
            raise ValueError("Harness² accepts text, images and workspace paths.")
        elif isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(parts), images


def _messages(input_value: str | list[dict]) -> tuple[list[dict], str, list[dict]]:
    # The runner sends Responses items. Accept role-only messages from direct clients too.
    if isinstance(input_value, list):
        input_value = [
            {"type": "message", **item} if "role" in item else item
            for item in input_value
        ]
    translated = _translate_input_to_messages(
        input_value,
        include_tool_history=True,
        preserve_empty_initiating_message=True,
        preserve_content_blocks=True,
    )
    prompt, images = "", []
    if translated and translated[-1]["role"] == "user":
        prompt, images = _content(translated.pop()["content"], fresh=True)
    history = []
    pending = {}
    for message in translated:
        role, content = message["role"], message["content"]
        call_id = message.get("metadata", {}).get("call_id")
        if role == "tool_call" and call_id and content["tool"] != "harness2_verify":
            pending[call_id] = {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": content["tool"],
                    "arguments": json.dumps(content["args"]),
                },
            }
        elif role == "tool_result" and call_id in pending:
            call = pending.pop(call_id)
            history.extend(
                [
                    {"role": "assistant", "content": None, "tool_calls": [call]},
                    {"role": "tool", "tool_call_id": call_id, "content": content},
                ]
            )
        elif role in {"user", "assistant"}:
            pending.clear()
            text, _ = _content(content)
            if text:
                history.append({"role": role, "content": text})
    if images and not prompt.strip():
        prompt = "Review the attached image."
    return history, prompt, images


def _runner_api_key() -> str | None:
    key = os.environ.get("H2_API_KEY")
    key_file = os.environ.get("H2_API_KEY_FILE")
    if not key_file:
        return key
    if key is not None:
        raise ValueError("Set only one of H2_API_KEY and H2_API_KEY_FILE.")
    try:
        with Path(key_file).open(encoding="utf-8") as stream:
            key = stream.read(8194)
    except (OSError, UnicodeError):
        raise ValueError("No readable Harness² inference API key.") from None
    if len(key) >= 8194:
        raise ValueError("Invalid inference API key.")
    return key.rstrip("\r\n")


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


class OmnigentWorkspace(WorkspaceTools):
    """Add learned resource tools to the runner's catalog-based workspace."""

    def schemas(self) -> list[dict]:
        resources = {"use_skill": "Retrieve saved advisory guidance by ID."}
        if self.checks_enabled:
            resources["run_workflow"] = "Run a saved workflow of approved checks by ID."
        return [
            *super().schemas(),
            *(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": description,
                        "parameters": {
                            "type": "object",
                            "properties": {"id": {"type": "string"}},
                            "required": ["id"],
                            "additionalProperties": False,
                        },
                    },
                }
                for name, description in resources.items()
            ),
        ]

    async def call(self, name: str, arguments: dict) -> dict:
        if name not in {"use_skill", "run_workflow"}:
            return await super().call(name, arguments)
        if arguments.keys() != {"id"}:
            raise ValueError("Provide a single learned resource ID.")
        spec = (await self.snapshot())["spec"]
        allowed = set(self._catalog)
        if name == "use_skill":
            return {"guidance": engine.skill_guidance(spec, arguments["id"], allowed)}
        if not self.checks_enabled:
            raise ValueError("Runner workflows require an approved check catalog.")
        checks = engine.workflow_plan(spec, arguments["id"], allowed)
        receipts = await cancellable(
            engine.run_checks, checks, self._catalog, self._workspace
        )
        return {"receipts": receipts}


class OmnigentTools:
    """Merge Harness² controls with the tool schemas and dispatcher of this turn."""

    def __init__(
        self,
        ctx: TurnContext,
        agent: str,
        workspace: WorkspaceTools,
        schemas: list[dict],
        gate: HookGate | None = None,
        todos: TodoList | None = None,
    ):
        self.gate = gate or HookGate()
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
        self.todos = todos if todos is not None else TodoList()
        if "todo" not in self.upstream:
            self.local["todo"] = todo_schema()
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
        receipts = await self.workspace.verify()
        return await self.gate.verify(await self._release(receipts), self._hook_checks)

    async def _hook_checks(self, names):
        authorized, denial = await self.tool_policy("run_checks", {})
        if authorized != {}:
            raise ValueError(denial or "Omnigent withheld hook approval.")
        receipts = await cancellable(
            engine.run_checks, names, self.workspace._catalog, self.workspace._workspace
        )
        return await self._release([{**r, "max_retries": 1} for r in receipts])

    async def _release(self, receipts):
        if receipts:
            data = {
                "name": "run_checks",
                "arguments": {},
                "result": {"receipts": receipts},
            }
            verdict, allowed = await _authorize(
                self.ctx,
                "PHASE_TOOL_RESULT",
                data,
                subject="the completion check results",
            )
            if not allowed or (
                verdict.data
                and verdict.data.get("result", data["result"]) != data["result"]
            ):
                raise ValueError(
                    "Omnigent policy withheld the completion check results."
                )
        return receipts

    async def call(self, name: str, arguments: dict) -> dict:
        if name not in self.local and name not in self.upstream:
            return {"error": f"Unknown tool: {name}"}

        authorized, denial = await self.tool_policy(name, arguments)
        if authorized is None:
            return {"error": denial}
        if name == "run_workflow" and name in self.local:
            checks_allowed, denial = await self.tool_policy("run_checks", {})
            if checks_allowed != {}:
                return {
                    "error": denial
                    or "Omnigent policy withheld approval to run checks."
                }
        call_id = _new_id("call")
        encoded = json.dumps(authorized)
        if name in self.upstream:

            async def dispatch():
                output = await self.ctx.dispatch_tool(
                    call_id, name, encoded, self.agent
                )
                try:
                    result = json.loads(output)
                except (ValueError, TypeError, RecursionError):
                    result = output[:_MAX_TOOL_OUTPUT]
                return result if isinstance(result, dict) else {"result": result}

            if self.workspace_checks and name in engine.HOOK_TOOLS:
                spec = (await self.snapshot())["spec"]
                before, after = file_hooks(
                    spec,
                    name,
                    authorized,
                    self.workspace._catalog,
                    self.workspace._workspace,
                )
                return await self.gate.around(
                    before, after, self._hook_checks, dispatch
                )
            return await dispatch()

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
        try:
            if name == "todo":
                result = self.todos.todo(authorized)
            else:
                result = await self.workspace.call(name, authorized)
        except ValueError as exc:
            # Surface validation messages (e.g. a malformed propose_patch or a
            # stale base digest): the model can only retry correctly if it sees
            # what the local tool rejected. Workspace path errors are already
            # rewritten to fixed strings in workspace.py, so nothing private
            # from the filesystem leaks through here.
            message = str(exc).strip()
            result = {
                "error": message[:_MAX_TOOL_OUTPUT]
                or "Harness² could not complete the local tool."
            }
        except (OSError, RuntimeError):
            result = {"error": "Harness² could not complete the local tool."}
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


class _Injections:
    """Forward Omnigent steered input into a running Harness² turn."""

    def __init__(self, ctx: TurnContext) -> None:
        self.ctx = ctx
        self.queue: asyncio.Queue[tuple[str | None, str]] = asyncio.Queue(maxsize=8)
        self.awaiting_ack: list[tuple[str, str]] = []

    async def watch(self) -> None:
        seen = set()
        while injection := await self.ctx.next_injection():
            injection_id = injection.injection_id
            if injection_id and injection_id in seen:
                continue
            try:
                _, text, attachments = _messages(injection.input)
            except ValueError:
                return
            if (
                attachments
                or not text.strip()
                or len(json.dumps(text)) > MAX_TOOL_ARGUMENT_BYTES
            ):
                # The runner keeps this input buffered for an ordinary next turn.
                return
            await self.queue.put((injection_id, text))
            if injection_id:
                seen.add(injection_id)

    def steer(self) -> str | None:
        if self.ctx.cancelled.is_set():
            raise asyncio.CancelledError
        try:
            injection_id, text = self.queue.get_nowait()
        except asyncio.QueueEmpty:
            return None
        if injection_id:
            self.awaiting_ack.append((injection_id, text))
        return text

    def acknowledge(self, messages: list[dict]) -> None:
        """Report which steered inputs the model has now seen."""
        for injection_id, text in self.awaiting_ack:
            if any(
                message["role"] == "user" and message["content"] == text
                for message in messages
            ):
                self.ctx.emit(
                    InjectionConsumedEvent(
                        type="injection.consumed", injection_id=injection_id
                    )
                )
        self.awaiting_ack.clear()


class _ModelRunner:
    """One turn's model call: policy gates, stream capture and usage totals."""

    def __init__(
        self,
        ctx: TurnContext,
        request: CreateResponseRequest,
        selected: str,
        chunks: list[str],
        injections: _Injections,
        *,
        base_url: str,
    ) -> None:
        self.ctx = ctx
        self.request = request
        self.selected = selected
        self.chunks = chunks
        self.injections = injections
        self.last_usage: dict | None = None
        self.chunk_bytes = 0
        self.cost_complete = True
        self.provider = ChatModel(
            base_url=base_url,
            model=selected,
            api_key=_runner_api_key(),
            reasoning_effort=(request.reasoning or {}).get("effort"),
            on_delta=self.capture,
        )
        self.context_window = getattr(self.provider, "context_window", None)

    async def capture(self, text: str) -> None:
        self.chunk_bytes += len(text.encode("utf-8"))
        if self.chunk_bytes <= MAX_ASSISTANT_BYTES:
            self.chunks.append(text)

    async def __call__(self, messages: list[dict], schemas: list[dict]) -> dict:
        provider = self.provider
        self.chunks.clear()
        self.chunk_bytes = 0
        latest = next(
            message["content"]
            for message in reversed(messages)
            if message["role"] == "user"
        )
        text, _ = _content(latest)
        payload = {
            "model": self.selected,
            "messages_count": len(messages),
            "tools_count": len(schemas),
            "system_prompt_preview": (self.request.instructions or "")[:200],
            "last_user_message": text[:500],
        }
        verdict, allowed = await _authorize(
            self.ctx,
            "PHASE_LLM_REQUEST",
            payload,
            subject=f"an inference request to {self.selected}",
        )
        if not allowed:
            raise ProviderError("Omnigent policy denied the inference request.")
        if verdict.data and any(
            payload.get(key) != value for key, value in verdict.data.items()
        ):
            raise ProviderError(
                "Omnigent policy returned an unsupported inference request transformation."
            )
        self.injections.acknowledge(messages)
        response = await provider(messages, schemas)
        usage = self.last_usage = getattr(provider, "last_usage", None)
        if not isinstance(usage, dict) or "cost_usd" not in usage:
            self.cost_complete = False
            if self.ctx.provider_usage:
                self.ctx.provider_usage.pop("cost_usd", None)
        if isinstance(usage, dict) and usage:
            total = self.ctx.provider_usage or {"model": self.selected}
            cached = {
                key: usage[key]
                for key in (
                    "cache_creation_input_tokens",
                    "cache_read_input_tokens",
                )
                if key in usage
            }
            for key, source in (
                ("output_tokens", "completion_tokens"),
                ("total_tokens", "total_tokens"),
                *((key, key) for key in cached),
            ):
                if source in usage:
                    total[key] = total.get(key, 0) + usage[source]
            if "prompt_tokens" in usage:
                uncached = usage["prompt_tokens"] - sum(cached.values())
                total["input_tokens"] = total.get("input_tokens", 0) + uncached
            if "total_tokens" in usage:
                total["context_tokens"] = usage["total_tokens"]
            if self.cost_complete:
                total["cost_usd"] = total.get("cost_usd", 0) + usage["cost_usd"]
            self.ctx.provider_usage = total
        original_text = response.get("content")
        body = original_text if isinstance(original_text, str) else ""
        payload = {
            "model": self.selected,
            "text_preview": body[:500],
            "text": body[:MAX_ASSISTANT_BYTES],
            "tool_calls_count": len(response.get("tool_calls") or []),
        }
        verdict, allowed = await _authorize(
            self.ctx,
            "PHASE_LLM_RESPONSE",
            payload,
            subject=f"the inference response from {self.selected}",
        )
        if not allowed:
            raise ProviderError("Omnigent policy denied the inference response.")
        if verdict.data:
            if any(
                key != "text" and payload.get(key) != value
                for key, value in verdict.data.items()
            ):
                raise ProviderError(
                    "Omnigent policy returned an unsupported inference response transformation."
                )
            revised = verdict.data.get("text", body)
            if not isinstance(revised, str):
                raise ProviderError(
                    "Omnigent policy returned an invalid inference response."
                )
            if revised != body:
                self.chunks.clear()
                response = {**response, "content": revised}
        return response


class Harness2App(HarnessApp):
    """One Omnigent worker retains only its own ephemeral baseline draft."""

    def __init__(self) -> None:
        super().__init__()
        self._session_id: str | None = None
        self._memory: MemorySession | None = None
        self._gate = HookGate()
        self._todos = TodoList()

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

    def _bind(self, ctx: TurnContext) -> str:
        """Check that this worker serves the given Omnigent session."""
        session_id = ctx.session_id
        if not session_id or not _SESSION_ID.fullmatch(session_id):
            raise ValueError("Harness² requires a validated Omnigent session ID.")
        if self._session_id not in {None, session_id}:
            raise ValueError(
                "Harness² worker is bound to a different Omnigent session."
            )
        self._session_id = session_id
        return session_id

    @staticmethod
    def _model_choice(request: CreateResponseRequest) -> tuple[str, str]:
        """Resolve the inference endpoint and the allowlisted model to use."""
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
        return base_url, selected

    async def _drive(
        self, request: CreateResponseRequest, ctx: TurnContext
    ) -> tuple[dict, list[str]]:
        session_id = self._bind(ctx)
        base_url, selected = self._model_choice(request)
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
            work = OmnigentWorkspace(
                workspace=workspace, catalog=catalog, session=session, files=False
            )
            tools = OmnigentTools(
                ctx,
                request.model or "harness2",
                work,
                request.tools or [],
                self._gate,
                self._todos,
            )
            history, prompt, images = _messages(request.input)

            if not images:
                answer = await command_result(prompt, tools)
                if answer is not None:
                    return {"status": "completed", "text": answer}, []

            chunks: list[str] = []
            injections = _Injections(ctx)
            model = _ModelRunner(
                ctx, request, selected, chunks, injections, base_url=base_url
            )

            watcher = asyncio.create_task(injections.watch())
            try:
                result = await run_agent(
                    model=model,
                    tools=tools,
                    prompt=prompt,
                    max_turns=response_limit(),
                    instructions=request.instructions or "",
                    history=history,
                    on_event=lambda event: self._progress(ctx, request, event),
                    steering=injections.steer,
                    images=images,
                )
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
            if result["status"] == "completed" and "".join(chunks) == result["text"]:
                return result, chunks
            return result, []
        finally:
            if isinstance(session, SessionAPI):
                session.close()

    @staticmethod
    async def _progress(
        ctx: TurnContext, request: CreateResponseRequest, event: dict
    ) -> None:
        """Surface completion-check receipts as tool activity items."""
        if event["type"] != "checks" or not event.get("receipts"):
            return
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

    async def run_turn(self, request: CreateResponseRequest, ctx: TurnContext) -> None:
        if ctx.cancelled.is_set():
            return
        task = asyncio.create_task(self._drive(request, ctx))
        interrupt = asyncio.create_task(ctx.cancelled.wait())
        try:
            await asyncio.wait({task, interrupt}, return_when=asyncio.FIRST_COMPLETED)
            if ctx.cancelled.is_set():
                return
            result, chunks = await task
        finally:
            for pending in (task, interrupt):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(task, interrupt, return_exceptions=True)
        # Publish only the response approved by Omnigent policy and the completion gate.
        for text in chunks or [result["text"]]:
            if not text:
                continue
            ctx.emit(
                OutputTextDeltaEvent(type="response.output_text.delta", delta=text)
            )


def create_app():
    return Harness2App().build()
