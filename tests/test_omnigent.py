"""Run in an Omnigent environment with the Harness² wheel installed."""

import asyncio
import os
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from harness2.demo import _tool
from harness2.engine import baseline, digest


@unittest.skipUnless(os.environ.get("H2_TEST_OMNIGENT") == "1", "requires Omnigent")
class OmnigentTest(unittest.IsolatedAsyncioTestCase):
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
