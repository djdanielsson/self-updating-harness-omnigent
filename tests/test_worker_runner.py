"""Exercise worker isolation, accounting, and cancellation at the model boundary."""

import asyncio
import tempfile
import threading
import unittest
from collections import deque
from pathlib import Path
from unittest.mock import AsyncMock, patch

from harness2.demo import _tool
from harness2.worker_runner import run_worker
from harness2.workspace import WorkspaceTools


class WorkerRunnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.workspace = self.root / "checkout"
        self.workspace.mkdir()
        self.events = []

    async def run_task(self, model, **overrides):
        async def report(event):
            self.events.append(event)

        return await run_worker(
            **{
                "model": model,
                "workspace": self.workspace,
                "task": "Assigned task",
                "write": False,
                "max_turns": 4,
                "token_budget": 64_000,
                "timeout": 6,
                "report": report,
                "steering": None,
                **overrides,
            }
        )

    async def test_only_file_reads_and_referenced_workspace_guidance(self):
        (self.workspace / "src").mkdir()
        (self.workspace / "AGENTS.md").write_text("Root workspace guidance.")
        (self.workspace / "src" / "AGENTS.md").write_text("Subdirectory guidance.")
        (self.workspace / "src" / "task.txt").write_text("Named reference.")
        (self.workspace / ".env").write_text("Private credential.")
        model = AsyncMock(
            side_effect=[
                _tool("credential_in_tool_name"),
                _tool("read_file", path=".env"),
                _tool("create_file", path="unexpected.txt", content="blocked"),
                {"content": "Read-only findings"},
            ]
        )

        result = await self.run_task(model, task="Inspect @src/task.txt")

        self.assertEqual(result["status"], "completed")
        self.assertFalse((self.workspace / "unexpected.txt").exists())
        messages, schemas = model.await_args_list[0].args
        self.assertEqual(
            {schema["function"]["name"] for schema in schemas},
            {"read_file", "list_files", "find_files", "grep"},
        )
        for text in (
            "Root workspace guidance.",
            "Subdirectory guidance.",
            "Named reference.",
        ):
            self.assertIn(text, str(messages))
        self.assertNotIn("Private credential.", str(model.await_args_list))
        self.assertNotIn("credential_in_tool_name", str(self.events))
        self.assertNotIn(".env", str(self.events))
        self.assertNotIn("unexpected.txt", str(self.events))

    async def test_write_policy_is_limited_to_the_isolated_workspace(self):
        (self.workspace / "link").symlink_to(self.root)
        model = AsyncMock(
            side_effect=[
                _tool("create_file", path="link/outside.txt", content="blocked"),
                _tool("create_file", path="inside.txt", content="allowed"),
                {"content": "Updated inside.txt"},
            ]
        )
        model.last_usage = {
            "prompt_tokens": 500,
            "completion_tokens": 25,
            "metadata": "private",
        }

        result = await self.run_task(model, write=True)

        self.assertEqual(result["status"], "completed")
        self.assertEqual((self.workspace / "inside.txt").read_text(), "allowed")
        self.assertFalse((self.root / "outside.txt").exists())
        self.assertEqual(
            result["usage"],
            {"prompt_tokens": 1500, "completion_tokens": 75, "total_tokens": 1575},
        )
        self.assertEqual(result["estimated_tokens"], 0)
        self.assertNotIn("private", str(self.events))
        self.assertIn(
            {"type": "tool_result", "name": "create_file", "ok": True}, self.events
        )

    async def test_reported_usage_blocks_tool_execution(self):
        model = AsyncMock(
            return_value=_tool("create_file", path="over.txt", content="over")
        )
        model.last_usage = {"total_tokens": 8001}

        result = await self.run_task(model, write=True, token_budget=8000)

        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["turns"], 1)
        self.assertIn("token budget", result["text"])
        self.assertEqual(result["usage"], {"total_tokens": 8001})
        self.assertFalse((self.workspace / "over.txt").exists())
        self.assertEqual([event["type"] for event in self.events], ["request", "usage"])

    async def test_missing_usage_estimate_blocks_tool_execution(self):
        model = AsyncMock(
            return_value=_tool("create_file", path="over.txt", content="x" * 9000)
        )

        result = await self.run_task(model, write=True, token_budget=8000)

        self.assertEqual(result["status"], "blocked")
        self.assertIn("token budget", result["text"])
        self.assertEqual(result["usage"], {})
        self.assertGreater(result["estimated_tokens"], 8000)
        self.assertFalse((self.workspace / "over.txt").exists())

    async def test_request_estimate_includes_tools_and_prior_exchanges(self):
        model = AsyncMock(return_value=_tool("list_files", path="."))
        result = await self.run_task(model, token_budget=20)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["turns"], 0)
        model.assert_not_awaited()

        (self.workspace / "body.txt").write_text("x" * 7000)
        model.return_value = _tool("read_file", path="body.txt")
        result = await self.run_task(model, token_budget=8000)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["turns"], 1)
        self.assertIn("token budget", result["text"])
        model.assert_awaited_once()

    async def test_steering_discards_pending_model_tools(self):
        pending = deque()

        async def respond(messages, _schemas):
            if messages[-1]["content"] == "Assigned task":
                pending.append("Revised task")
                return _tool("create_file", path="old.txt", content="old")
            self.assertEqual(messages[-1]["content"], "Revised task")
            return {"content": "Revised findings"}

        result = await self.run_task(
            respond, write=True, steering=lambda: pending.popleft() if pending else None
        )

        self.assertEqual(result["text"], "Revised findings")
        self.assertEqual(result["turns"], 2)
        self.assertFalse((self.workspace / "old.txt").exists())
        self.assertIn({"type": "steering"}, self.events)

    async def test_time_and_turn_limits(self):
        async def slow(_messages, _schemas):
            await asyncio.Future()

        result = await self.run_task(slow, timeout=0.1)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("execution time limit", result["text"])

        model = AsyncMock(return_value=_tool("list_files", path="."))
        result = await self.run_task(model, max_turns=1)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["turns"], 1)
        self.assertIn("response limit", result["text"])
        model.assert_awaited_once()

    async def test_cancellation_waits_for_an_outstanding_file_write(self):
        started = threading.Event()
        release = threading.Event()
        write = WorkspaceTools._create_file

        def paused(tools, path, content):
            started.set()
            if not release.wait(5):
                raise TimeoutError
            return write(tools, path, content)

        model = AsyncMock(
            return_value=_tool("create_file", path="pending.txt", content="done")
        )
        with patch.object(WorkspaceTools, "_create_file", paused):
            worker = asyncio.create_task(self.run_task(model, write=True))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 5))
                worker.cancel()
                await asyncio.sleep(0)
                worker.cancel()
                await asyncio.sleep(0)
                self.assertFalse(worker.done())
                self.assertFalse((self.workspace / "pending.txt").exists())
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await worker
        self.assertEqual((self.workspace / "pending.txt").read_text(), "done")
