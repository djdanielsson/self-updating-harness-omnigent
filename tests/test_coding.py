"""Integration tests for the standalone coding loop and recovery."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from harness2.cli import make_parser
from harness2.coding import CodingTools, attach
from harness2.conversation import Conversation
from harness2.demo import _script, _tool
from harness2.engine import baseline
from harness2.standalone import workspace_settings
from harness2.store import Store


class CodingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.work = self.root / "app"
        subprocess.run(["git", "init", "--quiet", self.work], check=True)
        db = f"sqlite:///{temp.name}/state.db"
        self.enterContext(
            patch.dict(os.environ, {"H2_DATABASE_URL": db, "H2_API_KEY": "hidden"})
        )
        self.store = Store(db)
        self.addCleanup(self.store.close)
        self.args = make_parser().parse_args(
            [
                "tui",
                "--workspace",
                str(self.work),
                "--ask",
                "--shell",
                "--write",
                "--auto-rollback",
                "--subagents",
                "1",
                "--model",
                "fixture",
            ]
        )
        self.catalog = {
            "invoice.contract": [
                sys.executable,
                "-I",
                "-c",
                "print('expected int');raise SystemExit(1)",
            ]
        }
        self.grant = self.store.new("app", "first", list(self.catalog))
        self.approve = AsyncMock(return_value=False)
        self.bind(self.grant)
        self.report = AsyncMock()

    def bind(self, grant):
        self.tools = CodingTools(
            self.args, self.store, grant, self.work, self.catalog, self.approve
        )
        self.chat = Conversation(self.store, grant)

    async def test_bash_and_edits_require_explicit_approval(self):
        args = {"command": "printf '%s' \"ok${H2_API_KEY:-}\""}
        self.assertIn("error", await self.tools.call("shell", args))
        self.assertIn(
            "error", await self.tools.call("create_file", {"path": "a", "content": "b"})
        )
        self.assertFalse((self.work / "a").exists())
        self.approve.return_value = True
        self.assertEqual((await self.tools.call("shell", args))["output"], "ok")
        self.assertEqual(self.approve.await_count, 3)
        self.args.write = False
        with self.assertRaisesRegex(ValueError, "--write"):
            workspace_settings(self.args)

    async def test_failed_check_produces_diagnostics_and_rollback_never_completes(self):
        (self.work / "invoice.json").write_text("{}")
        model = AsyncMock(
            side_effect=[
                await _script([], []),
                {"content": "Done."},
                {"content": "Now done."},
            ]
        )
        result = await self.tools.run(model, self.chat, "verify", self.report)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("expected int", json.dumps(model.await_args.args[0]))
        self.assertEqual(self.tools.journal.data["failures"], {"invoice.contract": 2})
        self.assertIn(
            "rollback", [call.args[0]["type"] for call in self.report.await_args_list]
        )
        self.assertEqual((await self.tools.snapshot())["spec"], baseline())
        self.assertEqual(self.chat.count, 0)

    async def test_recovery_marks_uncertain_tool_without_replaying_it(self):
        self.tools.journal.start("create x", 1)
        self.tools.journal.before(
            _tool("create_file", path="x", content="v")["tool_calls"][0]
        )
        self.bind(self.store.refresh("first"))
        self.assertEqual(self.tools.journal.picker("app")[0]["session_id"], "first")
        model = AsyncMock(return_value={"content": "Need to inspect first."})
        model.last_usage = {"total_tokens": 56, "cost_usd": 0.4}
        await self.tools.run(model, self.chat, "", self.report, recover=True)
        self.assertIn("Outcome unknown", json.dumps(model.await_args.args[0]))
        self.assertEqual(self.chat.count, 1)
        self.assertFalse((self.work / "x").exists())
        self.approve.assert_not_called()
        self.assertEqual(self.tools.journal.data["usage"]["total_tokens"], 56)
        self.bind(self.store.refresh("first"))
        self.assertFalse(self.tools.journal.interrupted)
        await self.tools.run(model, self.chat, "what happened?", self.report)
        self.assertIn("Outcome unknown", json.dumps(model.await_args.args[0]))

    async def test_parallel_tools_and_steering(self):
        barrier = asyncio.Barrier(2)
        original = self.tools.files.call

        async def sync(name, args):
            if name != "run_checks":
                await asyncio.wait_for(barrier.wait(), timeout=2)
            return await original(name, args)

        self.tools.files.call = sync
        two = _tool("list_files")
        two["tool_calls"] += _tool("git_status")["tool_calls"]
        model = AsyncMock(
            side_effect=[_tool("shell", command="exit 1"), two, {"content": "ok"}]
        )
        pending = iter([None, "Only inspect."])
        result = await self.tools.run(
            model,
            self.chat,
            "review",
            self.report,
            steering=lambda: next(pending, None),
        )
        self.approve.assert_not_called()
        self.assertEqual(result["status"], "completed", result)
        self.assertIn("Only inspect.", json.dumps(model.await_args.args[0]))
        replies = [
            json.loads(m["content"])
            for m in model.await_args.args[0]
            if m["role"] == "tool"
        ]
        self.assertEqual(len(replies), 2)
        self.assertTrue(all("error" not in r for r in replies), replies)

    async def test_delegation_is_read_only_and_bounded(self):
        model = AsyncMock(return_value={"content": "Found it."})
        with patch("harness2.coding.ChatModel", return_value=model):
            result = await self.tools.call("delegate", {"task": "Read project docs"})
            self.assertEqual(result["status"], "completed", result)
            offered = {s["function"]["name"] for s in model.await_args.args[1]}
            self.assertIn("read_file", offered)
            self.assertFalse(
                {"create_file", "shell", "delegate", "propose_patch"} & offered
            )
            with self.assertRaisesRegex(ValueError, "budget"):
                await self.tools.call("delegate", {"task": "Again"})

    async def test_image_and_instructions_are_current_request_only(self):
        (self.work / "AGENTS.md").write_text("Keep it small.")
        (self.work / "readme").write_text("Project reference.")
        image = self.root / "screenshot.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\nfixture")
        model = AsyncMock(return_value={"content": "ok"})
        await self.tools.run(
            model, self.chat, "Review @readme", self.report, image=attach(image)
        )
        context = json.dumps(model.await_args.args[0])
        for snippet in (
            "Keep it small.",
            "Project reference.",
            "data:image/png;base64,",
        ):
            self.assertIn(snippet, context)
        self.assertNotIn("base64", json.dumps(self.tools.journal.last()))
        await self.tools.run(model, self.chat, "Explain", self.report)
        self.assertNotIn("base64", json.dumps(model.await_args.args[0]))

    async def test_turn_and_recovery_complete_atomically(self):
        self.tools.journal.start("stale", 2)
        with self.assertRaisesRegex(ValueError, "Conversation changed"):
            self.tools.journal.finish({"status": "completed", "text": "must roll back"})
        self.assertEqual(self.store.chat("first")["count"], 0)
        self.assertEqual(self.tools.journal.last()["status"], "running")

    async def test_failed_file_hook_prevents_write_and_blocks_completion(self):
        self.approve.return_value = True
        spec = await self.tools.snapshot()
        await self.tools.call(
            "propose_patch",
            {
                "patch": {
                    "base": spec["digest"],
                    "schema": 1,
                    "add_skills": [{"id": "money", "guidance": "Use cents."}],
                    "add_workflows": [
                        {
                            "id": "audit",
                            "description": "Validate invoices",
                            "actions": [{"check": "invoice.contract"}],
                        }
                    ],
                    "add_hooks": [
                        {
                            "id": "guard",
                            "tool": "create_file",
                            "phase": "before",
                            "actions": [{"check": "invoice.contract"}],
                        }
                    ],
                }
            },
        )
        self.assertEqual(
            (await self.tools.call("use_skill", {"id": "money"}))["guidance"],
            "Use cents.",
        )
        receipt = (await self.tools.call("run_workflow", {"id": "audit"}))["receipts"][
            0
        ]
        self.assertFalse(receipt["ok"])
        model = AsyncMock(
            side_effect=[
                _tool("create_file", path="fail", content="x"),
                {"content": "done"},
                {"content": "done again"},
            ]
        )
        result = await self.tools.run(model, self.chat, "make file", self.report)
        self.assertFalse((self.work / "fail").exists())
        self.assertEqual(result["status"], "blocked")
        self.assertIn("Before-hook blocked", json.dumps(model.await_args.args[0]))

    async def test_recovery_must_recheck_failed_after_hook(self):
        self.approve.return_value = True
        self.args.auto_rollback = False
        await self.tools.call(
            "propose_patch",
            {
                "patch": {
                    "schema": 1,
                    "base": self.grant["digest"],
                    "add_hooks": [
                        {
                            "id": "guard",
                            "tool": "create_file",
                            "phase": "after",
                            "actions": [{"check": "invoice.contract"}],
                        }
                    ],
                }
            },
        )
        model = AsyncMock(
            side_effect=[
                _tool("create_file", path="invoice.json", content="{}"),
                {"content": "done"},
                {"content": "done again"},
            ]
        )
        result = await self.tools.run(model, self.chat, "write", self.report)
        self.assertEqual(result["status"], "blocked")
        self.bind(self.store.refresh("first"))
        finish = AsyncMock(return_value={"content": "done"})
        result = await self.tools.run(finish, self.chat, "", self.report, recover=True)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(self.chat.count, 0)
        self.assertEqual(self.tools.journal.pending_hooks, {"invoice.contract"})
        self.catalog["invoice.contract"] = [sys.executable, "-I", "-c", "pass"]
        self.bind(self.store.refresh("first"))
        result = await self.tools.run(finish, self.chat, "", self.report, recover=True)
        self.assertEqual(result["status"], "completed")
        self.assertFalse(self.tools.journal.pending_hooks)

    def test_hook_paths_include_all_edits_and_move_targets(self):
        from harness2.hooks import file_hooks

        spec = {
            "schema": 1,
            "rules": [],
            "hooks": [
                {
                    "id": "guard",
                    "tool": "edit_file",
                    "phase": "before",
                    "when": {"changed_paths": ["src/**"]},
                    "actions": [{"check": "invoice.contract"}],
                },
                {
                    "id": "renamed",
                    "tool": "move_file",
                    "phase": "after",
                    "when": {"changed_paths": ["src/**"]},
                    "actions": [{"check": "invoice.contract"}],
                },
            ],
        }
        self.assertEqual(
            file_hooks(
                spec,
                "edit_files",
                {"edits": [{"path": "other.py"}, {"path": "src/file.py"}]},
                self.catalog,
                self.work,
            ),
            (["invoice.contract"], []),
        )
        self.assertEqual(
            file_hooks(
                spec,
                "move_file",
                {"path": "other.py", "destination": "src/file.py"},
                self.catalog,
                self.work,
            ),
            ([], ["invoice.contract"]),
        )
