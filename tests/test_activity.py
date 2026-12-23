"""Verify the standalone runtime's public activity events."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from harness2.demo import _tool
from harness2.runtime import run_agent
from harness2.sessions import MemorySession
from harness2.workspace import WorkspaceTools


class ActivityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        workspace = self.enterContext(tempfile.TemporaryDirectory())
        self.session = MemorySession(["test.contract"])
        self.tools = WorkspaceTools(
            workspace=Path(workspace),
            catalog={"test.contract": ["unused"]},
            session=self.session,
            allow_write=True,
        )
        self.events = []

    async def record(self, event):
        self.events.append(event)

    async def run_model(self, model):
        return await run_agent(
            model=model, tools=self.tools, prompt="Task", on_event=self.record
        )

    async def test_plan_and_file_activity_preserve_model_context(self):
        patch = {
            "schema": 1,
            "base": self.session.inspect()["digest"],
            "policy": {"planning": "plan_first", "guidance": "private guidance"},
        }
        self.session.propose(patch)
        create = _tool("create_file", path="sample.txt", content="private file text")
        read = _tool("read_file", path="sample.txt")
        listing = _tool("list_files")
        calls = {
            "tool_calls": [msg["tool_calls"][0] for msg in (create, read, listing)]
        }

        async def model(messages, schemas):
            turn = self.events[-1]["turn"]
            self.assertEqual(self.events[-1], {"type": "request", "turn": turn})
            if turn == 1:
                self.assertEqual(schemas, [])
                return {"content": "Create and review the file."}
            if turn == 2:
                return calls
            self.assertIn("private file text", messages[-2]["content"])
            return {"content": "Done"}

        self.assertEqual((await self.run_model(model))["status"], "completed")
        self.assertEqual(
            self.events,
            [
                {"type": "request", "turn": 1},
                {"type": "planning", "text": "Create and review the file."},
                {"type": "request", "turn": 2},
                {"type": "tool", "name": "create_file", "path": "sample.txt"},
                {
                    "type": "tool_result",
                    "name": "create_file",
                    "path": "sample.txt",
                    "ok": True,
                    "summary": "Created file",
                },
                {"type": "tool", "name": "read_file", "path": "sample.txt"},
                {
                    "type": "tool_result",
                    "name": "read_file",
                    "path": "sample.txt",
                    "ok": True,
                    "summary": "Read file",
                },
                {"type": "tool", "name": "list_files", "path": "."},
                {
                    "type": "tool_result",
                    "name": "list_files",
                    "path": ".",
                    "ok": True,
                    "summary": "Listed 1 entry",
                },
                {"type": "request", "turn": 3},
                {"type": "checks", "receipts": []},
            ],
        )

    async def test_tool_errors_are_curated_and_manual_check_receipts_are_filtered(self):
        receipt = {
            "name": "test.contract",
            "ok": False,
            "exit_code": 1,
            "max_retries": 0,
        }
        self.tools.call = AsyncMock(
            side_effect=[
                {"receipts": [{**receipt, "output": "private check output"}]},
                ValueError("untrusted value from tool"),
                ValueError("workspace file digest is stale"),
            ]
        )
        self.tools.verify = AsyncMock(return_value=[])
        model = AsyncMock(
            side_effect=[
                _tool("run_checks"),
                _tool("edit_file", path=".env", old="hidden old", new="hidden new"),
                _tool(
                    "edit_file", path="sample.txt", old="hidden old", new="hidden new"
                ),
                {"content": "Done"},
            ]
        )

        self.assertEqual((await self.run_model(model))["status"], "completed")
        results = [event for event in self.events if event["type"] == "tool_result"]
        self.assertEqual(
            results,
            [
                {
                    "type": "tool_result",
                    "name": "run_checks",
                    "ok": False,
                    "receipts": [receipt],
                },
                {
                    "type": "tool_result",
                    "name": "edit_file",
                    "ok": False,
                    "error": "Tool execution failed.",
                },
                {
                    "type": "tool_result",
                    "name": "edit_file",
                    "path": "sample.txt",
                    "ok": False,
                    "error": "workspace file digest is stale",
                },
            ],
        )
        for hidden in (
            "untrusted value",
            ".env",
            "hidden old",
            "hidden new",
            "private check output",
        ):
            self.assertNotIn(hidden, json.dumps(self.events))

    async def test_cancelled_tool_leaves_no_result_event(self):
        self.tools.call = AsyncMock(side_effect=asyncio.CancelledError)
        with self.assertRaises(asyncio.CancelledError):
            await self.run_model(
                AsyncMock(return_value=_tool("read_file", path="sample.txt"))
            )
        self.assertEqual(
            self.events,
            [
                {"type": "request", "turn": 1},
                {"type": "tool", "name": "read_file", "path": "sample.txt"},
            ],
        )
