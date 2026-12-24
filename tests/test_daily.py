"""End-to-end terminal flows spanning UI, journal, approvals and the checkout."""

import asyncio
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from harness2.cli import make_parser
from harness2.demo import _tool
from harness2.planning import search
from harness2.provider import InferenceUnavailable, ProviderError
from harness2.routes import Fallback, diagnose
from harness2.store import Store
from harness2.tui import HarnessApp


class DailyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.work = root / "repo"
        self.work.mkdir()
        url = f"sqlite:///{root}/store.sqlite"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "H2_DATABASE_URL": url,
                    "XDG_STATE_HOME": str(root / "state"),
                    "H2_API_KEY": "a-secret",
                    "PRIVATE_KEY": "b-secret",
                },
                clear=False,
            )
        )
        self.store = Store(url)
        self.addCleanup(self.store.close)
        conf = root / "endpoints.json"
        conf.write_text(
            json.dumps(
                {
                    "other": {
                        "base_url": "https://other.invalid/v1",
                        "provider": "responses",
                        "key_env": "PRIVATE_KEY",
                        "model": "second",
                    }
                }
            )
        )
        args = make_parser().parse_args(
            [
                "tui",
                "--write",
                "--shell",
                "--session",
                "first",
                "--project",
                "app",
                "--profiles",
                str(conf),
                "--workspace",
                str(self.work),
                "--model",
                "fixture",
                "--base-url",
                "https://test.invalid/v1",
            ]
        )
        self.app = HarnessApp(args, self.store)

    async def send(self, pilot, value, answer=None):
        app = self.app
        app.enter_text(value)
        await pilot.pause()
        await pilot.press("enter")
        async with asyncio.timeout(8):
            if answer is not None:
                while app.job and app.approval is None:
                    await pilot.pause(0.02)
                self.assertIsNotNone(app.approval, value)
                app.enter_text(answer)
                await pilot.press("enter")
            while app.job:
                await pilot.pause(0.02)
        await pilot.pause()
        self.assertFalse(app.editor.text)

    async def test_plan_tasks_and_history_search(self):
        app = self.app
        model = AsyncMock(
            side_effect=[
                _tool("update_plan", items=[{"text": "Validate", "done": False}]),
                {"content": "Review 10% of input"},
            ]
        )
        with patch("harness2.tui.ChatModel", return_value=model):
            async with app.run_test() as pilot:
                await self.send(pilot, "/plan Outline a review")
                offered = {s["function"]["name"] for s in model.await_args.args[1]}
                self.assertIn("update_plan", offered)
                self.assertFalse(
                    {"shell", "create_file", "run_checks", "propose_patch"} & offered
                )
                self.assertTrue(app.tools.plan.enabled)
                self.assertEqual(app.tools.plan.items[0]["text"], "Validate")
                await self.send(pilot, "/tasks edit 1 Review outputs")
                await self.send(pilot, "/tasks done 1")
                await self.send(pilot, "/new")
                self.assertFalse(app.tools.plan.enabled)
                await self.send(pilot, "/resume first")
                self.assertEqual(
                    app.tools.plan.items, [{"text": "Review outputs", "done": True}]
                )
                await self.send(pilot, "/plan off")
                self.assertFalse(app.tools.plan.enabled)
                self.assertIn("first · turn 1", search(self.store, "app", "10%"))
                self.assertNotIn("first", search(self.store, "elsewhere", "review"))
                self.assertNotIn("first", search(self.store, "app", "%invalid"))
                await self.send(pilot, "/search review")

    async def test_timeline_and_worktree(self):
        app = self.app
        await asyncio.to_thread(
            subprocess.run, ["git", "init", "-q", self.work], check=True
        )
        await asyncio.to_thread(
            subprocess.run,
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                "commit",
                "--allow-empty",
                "-qm",
                "base",
            ],
            cwd=self.work,
            check=True,
        )
        model = AsyncMock(
            side_effect=[
                {"content": "ready"},
                _tool("create_file", path="two", content="hello"),
                {"content": "wrote"},
            ]
        )
        with patch("harness2.tui.ChatModel", return_value=model):
            async with app.run_test() as pilot:
                await self.send(pilot, "one")
                await self.send(pilot, "two")
                self.assertTrue((self.work / "two").exists())
                await self.send(pilot, "/fork review --at 1 --worktree")
                self.assertEqual(app.snapshot["session_id"], "review")
                self.assertEqual(app.conversation.count, 1)
                isolated = app.workspace
                self.assertNotEqual(isolated, self.work)
                self.assertFalse((isolated / "two").exists())
                await self.send(pilot, "/resume first")
                await self.send(pilot, "/rewind 1", "deny")
                self.assertEqual(app.conversation.count, 2)
                await self.send(pilot, "/rewind 1", "allow")
                self.assertEqual(app.conversation.count, 1)
                self.assertFalse((self.work / "two").exists())
                await self.send(pilot, "/resume review")
                self.assertEqual(app.workspace, isolated)

    async def test_shell_controls_and_scoped_approvals(self):
        app = self.app
        call = _tool("shell", command="printf ok")
        model = AsyncMock(
            side_effect=[call, {"content": "done"}, call, {"content": "again"}]
        )
        with patch("harness2.tui.ChatModel", return_value=model):
            async with app.run_test() as pilot:
                await self.send(pilot, "run", "session")
                self.assertEqual(len(app.tools.policy.entries()), 1)
                await self.send(pilot, "repeat")
                self.assertEqual(app.conversation.count, 2)
                await self.send(pilot, "/permissions revoke all")
                self.assertEqual(app.tools.policy.entries(), [])
                await self.send(pilot, "/shell export SAMPLE=fromsession")
                await self.send(pilot, '/shell printf "$SAMPLE"')
                self.assertIn("fromsession", app.live_output[app.bash_id][1])
                await self.send(pilot, "/bg sleep 40")
                jobs = (await app.tools.shell.call("shell_list", {}))["processes"]
                job = next(job for job in jobs if job["kind"] == "background")
                await self.send(pilot, "/stop " + job["id"])
                await self.send(pilot, "/new")
                self.assertFalse(app.tools.shell.active)

    async def test_switch_profiles_and_diagnostics(self):
        app = self.app
        async with app.run_test() as pilot:
            with patch("harness2.tui.ChatModel") as model:
                await self.send(pilot, "/provider other")
                app.make_model(app.model_id)
                self.assertEqual(model.call_args.kwargs["api_key"], "b-secret")
                self.assertEqual(model.call_args.kwargs["headers"], {})
                self.assertEqual(model.call_args.kwargs["provider"], "responses")
                await self.send(pilot, "/fallback backup")
                self.assertEqual(app.backup, "backup")
                await self.send(pilot, "/provider default")
                self.assertIsNone(app.backup)
                self.assertEqual(model.call_args.kwargs["api_key"], "a-secret")
            await self.send(pilot, "/doctor")
            output = await diagnose(self.work, app.args.base_url, app.model_id, {})
            self.assertNotIn("a-secret", str(output))

    async def test_fallback_is_limited_to_unavailable_endpoints(self):
        primary = AsyncMock(side_effect=InferenceUnavailable("try later"))
        backup = AsyncMock(return_value={"content": "ok"})
        changes = []
        model = Fallback(primary, backup, lambda: changes.append(True))
        await model([], [])
        await model([], [])
        primary.assert_awaited_once()
        self.assertEqual(changes, [True])
        primary.side_effect = ProviderError("refused")
        with self.assertRaises(ProviderError):
            await Fallback(primary, backup, lambda: None)([], [])
        self.assertEqual(backup.await_count, 2)
