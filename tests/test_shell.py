"""Local shell lifecycle and approval scope regressions."""

import asyncio
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from harness2.permissions import PermissionPolicy
from harness2.shell import ShellManager


@unittest.skipUnless(shutil.which("bash"), "Bash required")
class ShellTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "sub").mkdir()
        self.output = []
        self.produced = asyncio.Event()
        self.shell = ShellManager(self.root, self.receive)
        self.addAsyncCleanup(self.shell.close)

    def receive(self, event):
        self.output.append(event)
        self.produced.set()

    async def test_background_output_is_live_and_stop_updates_status(self):
        started = await self.shell.call(
            "shell_start", {"command": "printf hello; exec sleep 60"}
        )
        self.assertTrue(started["running"])
        await asyncio.wait_for(self.produced.wait(), 5)
        self.assertEqual(self.output[0]["id"], started["id"])
        args = {"id": started["id"]}
        current = await self.shell.call("shell_output", args)
        self.assertTrue(current["running"])
        self.assertEqual(current["output"], "hello")
        stopped = await self.shell.call("shell_stop", args)
        self.assertFalse(stopped["running"])
        self.assertIsNotNone(stopped["exit_code"])
        self.assertEqual(
            (await self.shell.call("shell_list", {}))["processes"], [stopped]
        )

    async def test_bash_session_retains_state_and_has_per_command_results(self):
        session = await self.shell.call("shell_session_start", {})
        args = {"id": session["id"]}
        initialized = await self.shell.call(
            "shell_session_run",
            {
                **args,
                "command": "cd sub; export V=ready; value() { printf '%s' \"$V\"; }; printf init",
            },
        )
        self.assertEqual(initialized["output"], "init")
        result = await self.shell.call(
            "shell_session_run", {**args, "command": "pwd; value; false"}
        )
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["output"], f"{self.root / 'sub'}\nready")
        tail = await self.shell.call("shell_output", args)
        self.assertEqual(tail["output"], "init" + result["output"])
        self.assertFalse(ShellManager.rememberable("shell_session_run"))
        await self.shell.close()
        self.assertFalse(self.shell.active)

    async def test_cancelling_foreground_reaps_process_and_limits_capture(self):
        result = await self.shell.call("shell", {"command": "printf '%09000d' 0"})
        self.assertEqual(len(result["output"]), 8192)
        self.produced.clear()
        task = asyncio.create_task(
            self.shell.call("shell", {"command": "printf hello; exec sleep 60"})
        )
        await asyncio.wait_for(self.produced.wait(), 5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.shell.active)


class PermissionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.workspace = self.root / "checkout"
        self.workspace.mkdir()
        self.state = self.root / "state"
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(self.state)}))
        self.policy = PermissionPolicy(self.workspace)
        self.command = {"command": "printf ready"}

    async def test_session_approval_matches_exact_action_and_can_be_revoked(self):
        prompt = AsyncMock(return_value="session")
        self.assertTrue(
            await self.policy.approve("shell", self.command, prompt, rememberable=True)
        )
        key = self.policy.entries()[0]["id"]
        prompt.return_value = False
        self.assertTrue(
            await self.policy.approve("shell", self.command, prompt, rememberable=True)
        )
        self.assertFalse(
            await self.policy.approve(
                "shell_start", self.command, prompt, rememberable=True
            )
        )
        self.assertFalse(
            await self.policy.approve(
                "shell", {"command": "printf ready "}, prompt, rememberable=True
            )
        )
        self.assertFalse(
            await PermissionPolicy(self.workspace).approve(
                "shell", self.command, prompt, rememberable=True
            )
        )
        self.assertTrue(self.policy.revoke(key))
        self.assertFalse(
            await self.policy.approve("shell", self.command, prompt, rememberable=True)
        )
        self.assertEqual(prompt.await_count, 5)

    @unittest.skipUnless(os.name == "posix", "POSIX permissions required")
    async def test_project_approval_is_private_scoped_and_visible_to_new_sessions(self):
        prompt = AsyncMock(return_value="project")
        self.assertTrue(
            await self.policy.approve("shell", self.command, prompt, rememberable=True)
        )
        key = self.policy.entries()[0]["id"]
        path = next(self.state.rglob(key))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(self.command["command"], path.read_text())
        other_workspace = self.root / "other"
        other_workspace.mkdir()
        prompt.return_value = False
        other = PermissionPolicy(other_workspace)
        resumed = PermissionPolicy(self.workspace)
        self.assertFalse(
            await other.approve("shell", self.command, prompt, rememberable=True)
        )
        self.assertTrue(
            await resumed.approve("shell", self.command, prompt, rememberable=True)
        )
        self.assertTrue(resumed.revoke(key))
        self.assertFalse(
            await self.policy.approve("shell", self.command, prompt, rememberable=True)
        )

    async def test_state_inside_checkout_rejects_project_and_allows_once(self):
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.workspace / "state")}):
            policy = PermissionPolicy(self.workspace)
        self.assertFalse(policy.project_available)
        prompt = AsyncMock(return_value="project")
        with self.assertRaises(ValueError):
            await policy.approve("shell", self.command, prompt, rememberable=True)
        prompt.return_value = "once"
        self.assertTrue(
            await policy.approve("shell", self.command, prompt, rememberable=True)
        )
        self.assertFalse((self.workspace / "state").exists())

    @unittest.skipUnless(os.name == "posix", "POSIX permissions required")
    async def test_symlinked_grant_directory_is_never_trusted(self):
        prompt = AsyncMock(return_value="project")
        self.assertTrue(
            await self.policy.approve("shell", self.command, prompt, rememberable=True)
        )
        directory = self.state / "harness2" / "permissions"
        relocated = self.workspace / "redirected"
        directory.rename(relocated)
        directory.symlink_to(relocated, target_is_directory=True)
        prompt.return_value = False
        self.assertFalse(
            await self.policy.approve("shell", self.command, prompt, rememberable=True)
        )
        self.assertEqual(self.policy.entries(), [])
