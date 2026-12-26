"""Run in an Omnigent environment with the Harness² wheel installed."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from harness2.demo import _tool
from harness2.engine import baseline, digest


@unittest.skipUnless(os.environ.get("H2_TEST_OMNIGENT") == "1", "requires Omnigent")
class OmnigentTest(unittest.IsolatedAsyncioTestCase):
    def test_runner_key_file_is_loaded_without_inline_credentials(self):
        from omnigent.community.harness.harness2.app import _runner_api_key

        with tempfile.TemporaryDirectory() as root:
            key = Path(root) / "provider.key"
            key.write_text("test-secret\n", encoding="utf-8")
            with patch.dict(os.environ, {"H2_API_KEY_FILE": str(key)}, clear=True):
                self.assertEqual(_runner_api_key(), "test-secret")
                with (
                    patch.dict(os.environ, {"H2_API_KEY": "another-secret"}),
                    self.assertRaisesRegex(ValueError, "Set only one of"),
                ):
                    _runner_api_key()

    async def test_registry_spec_and_runner_turn(self):
        from omnigent.harness_plugins import harness_modules
        from omnigent.runtime.harnesses._scaffold import (
            PolicyVerdictPayload,
            TurnContext,
        )
        from omnigent.server.schemas import CreateResponseRequest
        from omnigent.spec import load

        module = "omnigent.community.harness.harness2.app"
        self.assertEqual(harness_modules()["harness2"], module)
        agent = load(
            Path(__file__).resolve().parents[1] / "examples/omnigent/agent.yaml"
        )
        self.assertEqual(agent.executor.config["harness"], "harness2")
        from omnigent.community.harness.harness2.app import Harness2App, create_app

        self.assertTrue(create_app().routes)
        events = asyncio.Queue()
        ctx = TurnContext(
            "response", events, asyncio.Event(), session_id="test_session"
        )
        ctx.evaluate_policy = AsyncMock(
            return_value=PolicyVerdictPayload(action="POLICY_ACTION_ALLOW")
        )
        ctx.dispatch_tool = AsyncMock(return_value='{"content":"hello"}')
        req = CreateResponseRequest(
            model="test",
            instructions="Be concise.",
            input=[
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Read and remember."}],
                }
            ],
            tools=[
                {
                    "type": "function",
                    "name": "read_file",
                    "parameters": {"type": "object"},
                }
            ],
        )
        model = AsyncMock(
            side_effect=[
                _tool("read_file", path="hello.txt"),
                _tool(
                    "propose_patch",
                    patch={
                        "schema": 1,
                        "base": digest(baseline()),
                        "policy": {"guidance": "Remember hello."},
                    },
                ),
                {"role": "assistant", "content": "Done"},
            ]
        )
        model.last_usage = {
            "prompt_tokens": 5,
            "completion_tokens": 1,
            "total_tokens": 6,
        }
        app = Harness2App()
        with (
            patch.dict(
                os.environ,
                {"H2_MODEL": "test-model", "H2_BASE_URL": "https://example.invalid/v1"},
                clear=True,
            ),
            patch(module + ".ChatModel", return_value=model),
        ):
            await asyncio.wait_for(app.run_turn(req, ctx), timeout=5)
            self.assertEqual(ctx.dispatch_tool.await_args.args[1], "read_file")
            self.assertIn("Be concise.", model.await_args_list[0].args[0][0]["content"])
            self.assertEqual(
                model.await_args_list[0].args[0][-1]["content"], "Read and remember."
            )
            self.assertIn("Remember hello.", model.await_args.args[0][1]["content"])
            self.assertEqual(ctx.provider_usage["input_tokens"], 15)
            emitted = []
            while not events.empty():
                emitted.append(events.get_nowait())
            self.assertEqual(emitted[-1].delta, "Done")
            self.assertIn(
                "PHASE_TOOL_CALL",
                [call.args[1] for call in ctx.evaluate_policy.await_args_list],
            )
            ctx.session_id = "different"
            with self.assertRaisesRegex(ValueError, "different Omnigent session"):
                await app.run_turn(req, ctx)

    async def test_unlimited_by_default_and_configurable_response_limit(self):
        from omnigent.server.schemas import CreateResponseRequest

        from omnigent.community.harness.harness2.app import Harness2App

        env = {"H2_MODEL": "base", "H2_BASE_URL": "https://example.invalid"}
        if binary := os.getenv("H2_NATIVE_CORE"):
            env["H2_NATIVE_CORE"] = binary
        request = CreateResponseRequest(model="agent", input="Inspect the harness.")
        with tempfile.TemporaryDirectory() as root:
            config = Path(root) / "config.toml"
            config.write_text("[runtime]\nmax_turns = 100\n", encoding="utf-8")
            env["XDG_CONFIG_HOME"] = root
            for configured, expected in ((False, 101), (True, 100)):
                with (
                    self.subTest(configured=configured),
                    patch.dict(os.environ, env, clear=True),
                ):
                    if configured:
                        os.environ["H2_CONFIG"] = str(config)
                    await self._run_with_response_budget(
                        Harness2App(), request, expected, completes=not configured
                    )

    async def _run_with_response_budget(self, app, request, expected, completes):
        from omnigent.runtime.harnesses._scaffold import (
            PolicyVerdictPayload,
            TurnContext,
        )

        ctx = TurnContext(
            "response", asyncio.Queue(), asyncio.Event(), session_id="limits"
        )
        ctx.evaluate_policy = AsyncMock(
            return_value=PolicyVerdictPayload(action="POLICY_ACTION_ALLOW")
        )
        replies = [_tool("inspect") for _ in range(100)]
        replies.append({"role": "assistant", "content": "Done"})
        model = AsyncMock(side_effect=replies)
        model.context_window = 1_000_000
        model.last_usage = {
            "prompt_tokens": 47_900,
            "completion_tokens": 100,
            "total_tokens": 48_000,
        }
        with patch(
            "omnigent.community.harness.harness2.app.ChatModel",
            return_value=model,
        ):
            result, _ = await app._drive(request, ctx)
        self.assertEqual(ctx.provider_usage["context_tokens"], 48_000)
        self.assertEqual(model.await_count, expected)
        if completes:
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["text"], "Done")
        else:
            self.assertEqual(result["status"], "blocked")
            self.assertIn("response limit for this request (100/100)", result["text"])

    def test_response_limit_rejects_invalid_runner_settings(self):
        from harness2.config import response_limit

        for value in ("", "0", "-1", "1.5", "unlimited"):
            with (
                self.subTest(value=value),
                patch.dict(os.environ, {"H2_MAX_TURNS": value}),
                self.assertRaisesRegex(ValueError, "H2_MAX_TURNS"),
            ):
                response_limit()

    async def test_streaming_holds_text_until_full_response_policy(self):
        from omnigent.runtime.harnesses._scaffold import (
            PolicyVerdictPayload,
            TurnContext,
        )
        from omnigent.server.schemas import CreateResponseRequest

        from omnigent.community.harness.harness2.app import Harness2App

        request = CreateResponseRequest(model="agent", input="Return the result.")
        for allowed in (True, False):
            with self.subTest(allowed=allowed):
                events = asyncio.Queue()
                ctx = TurnContext(
                    "response", events, asyncio.Event(), session_id="session"
                )
                policy_entered = asyncio.Event()
                policy_release = asyncio.Event()

                async def policy(
                    evaluation_id,
                    phase,
                    data,
                    *,
                    policy_entered=policy_entered,
                    policy_release=policy_release,
                    allowed=allowed,
                ):
                    if phase == "PHASE_LLM_RESPONSE":
                        self.assertEqual(data["text"], "Private text")
                        policy_entered.set()
                        await policy_release.wait()
                        if not allowed:
                            return PolicyVerdictPayload(action="POLICY_ACTION_DENY")
                    return PolicyVerdictPayload(action="POLICY_ACTION_ALLOW")

                async def respond(messages, tools):
                    capture = factory.call_args.kwargs["on_delta"]
                    await capture("Private ")
                    await capture("text")
                    return {"role": "assistant", "content": "Private text"}

                ctx.evaluate_policy = policy
                model = AsyncMock(side_effect=respond)
                model.last_usage = {
                    "prompt_tokens": 8,
                    "completion_tokens": 2,
                    "total_tokens": 10,
                    "cost_usd": 0.001,
                }
                with (
                    patch.dict(
                        os.environ,
                        {
                            "H2_MODEL": "actual",
                            "H2_BASE_URL": "https://example.invalid/v1",
                        },
                        clear=True,
                    ),
                    patch(
                        "omnigent.community.harness.harness2.app.ChatModel",
                        return_value=model,
                    ) as factory,
                ):
                    task = asyncio.create_task(Harness2App().run_turn(request, ctx))
                    try:
                        await asyncio.wait_for(policy_entered.wait(), 3)
                        self.assertTrue(events.empty())
                    finally:
                        policy_release.set()
                        await asyncio.wait_for(task, 3)
                deltas = []
                while not events.empty():
                    event = events.get_nowait()
                    if event.type == "response.output_text.delta":
                        deltas.append(event.delta)
                if allowed:
                    self.assertEqual(deltas, ["Private ", "text"])
                else:
                    self.assertEqual(
                        deltas, ["Omnigent policy denied the inference response."]
                    )
                self.assertEqual(
                    ctx.provider_usage,
                    {
                        "model": "actual",
                        "input_tokens": 8,
                        "output_tokens": 2,
                        "total_tokens": 10,
                        "context_tokens": 10,
                        "cost_usd": 0.001,
                    },
                )

    async def test_steering_replays_history_and_acknowledges_consumed_input(self):
        from omnigent.runtime.harnesses._scaffold import (
            PolicyVerdictPayload,
            TurnContext,
        )
        from omnigent.server.schemas import CreateResponseRequest

        from omnigent.community.harness.harness2.app import Harness2App

        events = asyncio.Queue()
        ctx = TurnContext("response", events, asyncio.Event(), session_id="session")
        ctx.evaluate_policy = AsyncMock(
            return_value=PolicyVerdictPayload(action="POLICY_ACTION_ALLOW")
        )
        ctx.dispatch_tool = AsyncMock()
        started = asyncio.Event()
        delivered = asyncio.Event()
        release = asyncio.Event()
        next_injection = ctx.next_injection

        async def wait_for_injection():
            injection = await next_injection()
            delivered.set()
            return injection

        ctx.next_injection = wait_for_injection
        image = "data:image/png;base64,AA=="
        request = CreateResponseRequest(
            model="agent",
            previous_response_id="previous",
            model_override="allowed",
            reasoning={"effort": "high"},
            input=[
                {"role": "user", "content": "Prior task"},
                {
                    "type": "function_call",
                    "call_id": "old_call",
                    "name": "read_file",
                    "arguments": '{"path":"old.txt"}',
                },
                {
                    "type": "function_call_output",
                    "call_id": "old_call",
                    "output": "Prior result",
                },
                {"role": "assistant", "content": "Prior answer"},
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "Read this"},
                        {"type": "input_image", "image_url": image},
                    ],
                },
            ],
            tools=[
                {
                    "type": "function",
                    "name": "read_file",
                    "parameters": {"type": "object"},
                }
            ],
        )
        messages_by_call = []

        async def model(messages, tools):
            messages_by_call.append(messages)
            if len(messages_by_call) == 1:
                started.set()
                await release.wait()
                return _tool("read_file", path="should-not-read.txt")
            return {"role": "assistant", "content": "Updated response"}

        with (
            patch.dict(
                os.environ,
                {
                    "H2_MODEL": "original",
                    "H2_BASE_URL": "https://example.invalid/v1",
                    "H2_ALLOWED_MODELS": "allowed",
                },
                clear=True,
            ),
            patch(
                "omnigent.community.harness.harness2.app.ChatModel", return_value=model
            ) as factory,
        ):
            task = asyncio.create_task(Harness2App().run_turn(request, ctx))
            try:
                await asyncio.wait_for(started.wait(), 3)
                injection = CreateResponseRequest(
                    model="agent", injection_id="inj_1", input="Do not read any files."
                )
                ctx._push_injection(injection)
                ctx._push_injection(injection)
                await asyncio.wait_for(delivered.wait(), 3)
            finally:
                release.set()
                await asyncio.wait_for(task, 3)
        self.assertEqual(factory.call_args.kwargs["model"], "allowed")
        self.assertEqual(factory.call_args.kwargs["reasoning_effort"], "high")
        self.assertEqual(len(messages_by_call), 2)
        self.assertEqual(
            messages_by_call[0][-1]["content"][1]["image_url"]["url"], image
        )
        self.assertIn(
            {"role": "tool", "tool_call_id": "old_call", "content": "Prior result"},
            messages_by_call[0],
        )
        self.assertEqual(messages_by_call[1][-1]["content"], "Do not read any files.")
        ctx.dispatch_tool.assert_not_awaited()
        seen = []
        while not events.empty():
            seen.append(events.get_nowait())
        self.assertEqual(
            [
                event.injection_id
                for event in seen
                if event.type == "injection.consumed"
            ],
            ["inj_1"],
        )
        self.assertEqual(seen[-1].delta, "Updated response")

    async def test_learned_resources_run_through_tool_policy(self):
        from omnigent.runtime.harnesses._scaffold import (
            PolicyVerdictPayload,
            TurnContext,
        )

        from harness2.sessions import MemorySession
        from omnigent.community.harness.harness2.app import (
            OmnigentTools,
            OmnigentWorkspace,
        )

        configured_catalog = {"lint": ["approved-linter"]}
        session = MemorySession(["lint"])
        session.propose(
            {
                "schema": 1,
                "base": digest(baseline()),
                "add_skills": [
                    {
                        "id": "review",
                        "description": "Review",
                        "guidance": "Check the result.",
                    }
                ],
                "add_workflows": [
                    {
                        "id": "verify",
                        "description": "Verify",
                        "actions": [{"check": "lint"}],
                    }
                ],
            }
        )
        root = Path.cwd()
        workspace = OmnigentWorkspace(
            workspace=root, catalog=configured_catalog, session=session, files=False
        )
        receipts = [{"name": "lint", "ok": True, "exit_code": 0}]

        for allowed in (True, False):
            with self.subTest(allowed=allowed):
                ctx = TurnContext(
                    "response", asyncio.Queue(), asyncio.Event(), session_id="session"
                )

                async def evaluate(evaluation_id, phase, data, *, allowed=allowed):
                    if data["name"] == "run_checks" and not allowed:
                        return PolicyVerdictPayload(action="POLICY_ACTION_DENY")
                    return PolicyVerdictPayload(action="POLICY_ACTION_ALLOW")

                ctx.evaluate_policy = evaluate
                tools = OmnigentTools(ctx, "agent", workspace, [])
                self.assertEqual(
                    await tools.call("use_skill", {"id": "review"}),
                    {"guidance": "Check the result."},
                )
                with patch(
                    "omnigent.community.harness.harness2.app.cancellable",
                    new_callable=AsyncMock,
                    return_value=receipts,
                ) as run:
                    outcome = await tools.call("run_workflow", {"id": "verify"})
                    if allowed:
                        self.assertEqual(outcome, {"receipts": receipts})
                        self.assertEqual(
                            run.await_args.args[1:],
                            (["lint"], configured_catalog, root),
                        )
                    else:
                        self.assertIn("error", outcome)
                        run.assert_not_awaited()

    async def test_local_tool_validation_error_is_reported(self):
        from omnigent.runtime.harnesses._scaffold import (
            PolicyVerdictPayload,
            TurnContext,
        )

        from harness2.sessions import MemorySession
        from omnigent.community.harness.harness2.app import (
            OmnigentTools,
            OmnigentWorkspace,
        )

        ctx = TurnContext(
            "response", asyncio.Queue(), asyncio.Event(), session_id="session"
        )
        ctx.evaluate_policy = AsyncMock(
            return_value=PolicyVerdictPayload(action="POLICY_ACTION_ALLOW")
        )
        workspace = OmnigentWorkspace(
            workspace=Path.cwd(),
            catalog={},
            session=MemorySession([]),
            files=False,
        )
        tools = OmnigentTools(ctx, "agent", workspace, [])
        outcome = await tools.call(
            "propose_patch",
            {"patch": {"schema": 1, "base_digest": "0" * 64}},
        )
        self.assertIn("base", outcome["error"])
        self.assertNotIn("could not complete the local tool", outcome["error"])

    async def test_upstream_write_is_gated_by_the_matching_file_hook(self):
        from omnigent.runtime.harnesses._scaffold import (
            PolicyVerdictPayload,
            TurnContext,
        )

        from harness2.sessions import MemorySession
        from omnigent.community.harness.harness2.app import (
            OmnigentTools,
            OmnigentWorkspace,
        )

        ctx = TurnContext(
            "response", asyncio.Queue(), asyncio.Event(), session_id="session"
        )
        ctx.evaluate_policy = AsyncMock(
            return_value=PolicyVerdictPayload(action="POLICY_ACTION_ALLOW")
        )
        ctx.dispatch_tool = AsyncMock(return_value="{}")
        session = MemorySession(["lint"])
        session.propose(
            {
                "schema": 1,
                "base": digest(baseline()),
                "add_hooks": [
                    {
                        "id": "guard",
                        "phase": "before",
                        "tool": "edit_file",
                        "actions": [{"check": "lint"}],
                    }
                ],
            }
        )
        work = OmnigentWorkspace(
            workspace=Path.cwd(),
            catalog={"lint": ["approved-linter"]},
            session=session,
            files=False,
        )
        tools = OmnigentTools(
            ctx,
            "agent",
            work,
            [
                {
                    "type": "function",
                    "name": "edit_file",
                    "description": "edit",
                    "parameters": {"type": "object"},
                }
            ],
        )
        with patch(
            "omnigent.community.harness.harness2.app.cancellable",
            new_callable=AsyncMock,
            return_value=[{"name": "lint", "ok": False, "exit_code": 1}],
        ):
            result = await tools.call("edit_file", {"path": "src/a.py"})
            self.assertIn("Before-hook", result["error"])
            ctx.dispatch_tool.assert_not_awaited()
            self.assertFalse((await tools.verify())[0]["ok"])
        self.assertTrue(
            any(
                call.args[1] == "PHASE_TOOL_RESULT"
                for call in ctx.evaluate_policy.await_args_list
            )
        )

    async def test_todos_span_turns_and_obey_runner_policy(self):
        from omnigent.runtime.harnesses._scaffold import (
            PolicyVerdictPayload,
            TurnContext,
        )
        from omnigent.server.schemas import CreateResponseRequest

        from omnigent.community.harness.harness2.app import Harness2App

        ctx = TurnContext(
            "response", asyncio.Queue(), asyncio.Event(), session_id="todo_session"
        )
        ctx.dispatch_tool = AsyncMock()
        results = []

        async def policy(evaluation_id, phase, data):
            if phase == "PHASE_TOOL_CALL" and data["arguments"].get("action") == "done":
                return PolicyVerdictPayload(action="POLICY_ACTION_DENY")
            if phase == "PHASE_TOOL_RESULT":
                results.append(data["result"])
            return PolicyVerdictPayload(action="POLICY_ACTION_ALLOW")

        ctx.evaluate_policy = policy
        request = CreateResponseRequest(model="agent", input="Track this task.")
        app = Harness2App()
        finish = {"role": "assistant", "content": "Tracked."}
        model = AsyncMock(
            side_effect=[
                _tool("todo", action="add", text="Check receipts"),
                finish,
                _tool("todo", action="done", item=1),
                _tool("todo", action="list"),
                finish,
            ]
        )
        model.last_usage = None
        with (
            patch.dict(
                os.environ,
                {"H2_MODEL": "fixture", "H2_BASE_URL": "https://example.invalid/v1"},
                clear=True,
            ),
            patch(
                "omnigent.community.harness.harness2.app.ChatModel", return_value=model
            ),
        ):
            await app.run_turn(request, ctx)
            await app.run_turn(request, ctx)
        ctx.dispatch_tool.assert_not_called()
        self.assertIn(
            "todo", {t["function"]["name"] for t in model.await_args_list[0].args[1]}
        )
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        self.assertEqual(
            results[1]["items"],
            [{"item": 1, "text": "Check receipts", "status": "pending"}],
        )

    async def test_hosted_commands_share_tools_and_respect_policy_without_inference(
        self,
    ):
        from omnigent.runtime.harnesses._scaffold import (
            PolicyVerdictPayload,
            TurnContext,
        )
        from omnigent.server.schemas import CreateResponseRequest

        from omnigent.community.harness.harness2.app import Harness2App

        app = Harness2App()
        calls = []

        async def policy(evaluation_id, phase, data):
            if phase == "PHASE_TOOL_CALL":
                calls.append(data["name"])
                if data["arguments"].get("action") == "done":
                    return PolicyVerdictPayload(action="POLICY_ACTION_DENY")
            return PolicyVerdictPayload(action="POLICY_ACTION_ALLOW")

        async def execute(command):
            ctx = TurnContext(
                "response", asyncio.Queue(), asyncio.Event(), session_id="hosted"
            )
            ctx.evaluate_policy = policy
            request = CreateResponseRequest(
                model="agent",
                input=[
                    {"role": "user", "content": "/todo add already executed"},
                    {"role": "assistant", "content": "OK"},
                    {"role": "user", "content": command},
                ],
            )
            result, _ = await app._drive(request, ctx)
            return result["text"]

        with (
            patch.dict(
                os.environ,
                {"H2_MODEL": "test", "H2_BASE_URL": "https://example.invalid"},
                clear=True,
            ),
            patch("omnigent.community.harness.harness2.app.ChatModel") as model,
        ):
            self.assertIn("todo", await execute("/tools"))
            self.assertIn("Todo 0/1", await execute("/todo add Run tests"))
            self.assertIn("in_progress", await execute("/todo start 1"))
            self.assertIn("denied", await execute("/tasks done 1"))
            self.assertIn("in_progress  Run tests", await execute("/todo"))
            self.assertIn("Usage", await execute("/todo done bad"))
            self.assertIn("No changes", await execute("/diff"))
            self.assertIn("baseline", await execute("/harness"))
            self.assertEqual(calls, ["todo"] * 4 + ["inspect"] * 2)
            model.assert_not_called()
