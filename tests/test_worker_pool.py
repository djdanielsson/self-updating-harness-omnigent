"""Exercise session-owned workers with real worktrees and scripted models."""

import asyncio
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from harness2.demo import _tool
from harness2.journal import Journal
from harness2.planning import Plan
from harness2.store import Store
from harness2.worker_pool import WorkerPool


class WorkerPoolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.parent = self.root / "workspace"
        self.parent.mkdir()
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "XDG_STATE_HOME": str(self.root / "state"),
                    "H2_MODEL": "current",
                    "H2_ALLOWED_MODELS": "alternate",
                    "H2_MODEL_EFFORTS": '{"current":["low"],"alternate":["high"]}',
                },
            )
        )
        self.git("init", "-q")
        (self.parent / "base.txt").write_text("Committed baseline.\n")
        self.git("add", "base.txt")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "fixture",
        )
        self.store = Store(f"sqlite:///{self.root / 'state.db'}")
        self.addCleanup(self.store.close)
        self.grant = self.store.new("project", "session", [])
        self.options = SimpleNamespace(
            write=True,
            workers=2,
            worker_tokens=32_000,
            worker_turns=4,
            worker_seconds=10,
        )
        self.pool = self.make_pool(self.grant)

    def make_pool(self, grant):
        tools = SimpleNamespace(
            args=self.options,
            workspace=self.parent,
            journal=Journal(self.store, grant),
            plan=Plan(self.store, grant),
            model_id="current",
            reasoning_effort="low",
        )
        pool = WorkerPool(tools)
        pool.provider = "chat"
        pool.factory = Mock(return_value=AsyncMock(return_value={"content": "Done."}))
        self.addAsyncCleanup(pool.close)
        return pool

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.parent, check=True, capture_output=True, text=True
        ).stdout

    def worktrees(self):
        return {
            Path(line.removeprefix("worktree "))
            for line in self.git("worktree", "list", "--porcelain").splitlines()
            if line.startswith("worktree ")
        }

    async def wait(self, key):
        return await asyncio.wait_for(self.pool.wait(key), timeout=5)

    async def test_manual_workers_run_concurrently_in_distinct_checkouts(self):
        arrived = asyncio.Barrier(3)
        release = asyncio.Event()

        async def reply(_messages, _schemas):
            await arrived.wait()
            await release.wait()
            return {"content": "Done."}

        self.pool.factory.side_effect = [AsyncMock(side_effect=reply) for _ in range(2)]
        first = self.pool.start("First inspection", read_only=True)
        second = self.pool.start("Second inspection", read_only=True)
        try:
            await asyncio.wait_for(arrived.wait(), timeout=5)
            self.assertEqual(len(self.worktrees()), 3)
            with self.assertRaisesRegex(ValueError, "slots are busy"):
                self.pool.start("Third inspection")
            with self.assertRaisesRegex(ValueError, "Cancel the worker first"):
                self.pool.discard(first)
        finally:
            release.set()
        results = await asyncio.gather(self.wait(first), self.wait(second))
        self.assertEqual([worker["status"] for worker in results], ["completed"] * 2)
        self.assertEqual(self.worktrees(), {self.parent})

    async def test_steering_and_checklist_changes_reach_running_worker(self):
        self.pool.tools.plan.edit("add Inspect the baseline")
        entered = asyncio.Event()
        release = asyncio.Event()

        async def respond(_messages, _schemas):
            if not entered.is_set():
                entered.set()
                await release.wait()
                return _tool("create_file", path="stale.txt", content="stale")
            return {"content": "Updated findings."}

        model = AsyncMock(side_effect=respond)
        self.pool.factory.return_value = model
        key = self.pool.start("Follow the checklist", item=1)
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            self.pool.tell(key, "Only inspect committed files.")
            self.pool.tools.plan.edit("done 1")
        finally:
            release.set()

        worker = await self.wait(key)
        self.assertEqual(worker["status"], "completed")
        self.assertEqual(worker["text"], "Updated findings.")
        first_messages = model.await_args_list[0].args[0]
        second_messages = model.await_args_list[1].args[0]
        self.assertEqual(
            first_messages[-1]["content"], "Inspect the baseline\nFollow the checklist"
        )
        self.assertIn("Only inspect committed files.", second_messages[-1]["content"])
        self.assertIn("[x] Inspect the baseline", second_messages[-1]["content"])
        self.assertEqual(self.worktrees(), {self.parent})
        with self.assertRaisesRegex(ValueError, "no longer running"):
            self.pool.tell(key, "Too late.")

    async def test_immediate_and_inflight_cancel_leave_no_worktrees(self):
        immediate = self.pool.start("Cancel before the first request")
        self.pool.cancel(immediate)
        self.assertEqual((await self.wait(immediate))["status"], "cancelled")
        self.pool.factory.return_value.assert_not_awaited()
        self.assertEqual(self.worktrees(), {self.parent})

        entered = asyncio.Event()

        async def wait_for_cancellation(_messages, _schemas):
            entered.set()
            await asyncio.Future()

        self.pool.factory.return_value = wait_for_cancellation
        running = self.pool.start("Cancel during the first request")
        await asyncio.wait_for(entered.wait(), timeout=5)
        self.assertEqual(len(self.worktrees()), 2)
        self.pool.cancel(running)
        self.pool.cancel(running)
        self.assertEqual((await self.wait(running))["status"], "cancelled")
        self.assertEqual(self.worktrees(), {self.parent})
        resumed = self.make_pool(self.grant)
        self.assertEqual(resumed.get(running)["status"], "cancelled")

    async def test_worker_configuration_and_opt_in_delegation(self):
        self.options.workers = 0
        disabled = self.make_pool(self.grant)
        with self.assertRaisesRegex(ValueError, "allowance exhausted"):
            disabled.start("Delegation is disabled", delegated=True)
        disabled.factory.assert_not_called()

        for options, reason in (
            ({"model": "unlisted"}, "allowed worker model"),
            ({"model": "alternate", "effort": "low"}, "Unsupported worker thinking"),
            ({"turns": 5}, "Worker turns"),
            ({"tokens": 0}, "Worker tokens"),
            ({"seconds": True}, "Worker seconds"),
            ({"item": 2}, "checklist number"),
        ):
            with (
                self.subTest(options=options),
                self.assertRaisesRegex(ValueError, reason),
            ):
                self.pool.start("Invalid worker options", **options)
        self.pool.factory.assert_not_called()

        self.pool.tools.plan.save([], enabled=True)
        with self.assertRaisesRegex(ValueError, "/plan off"):
            self.pool.start("Planning only")
        self.pool.tools.plan.save([], enabled=False)

        key = self.pool.start(
            "Inspect with the alternate model",
            model="alternate",
            effort="high",
            read_only=True,
            turns=1,
            tokens=12_000,
            seconds=5,
        )
        worker = await self.wait(key)
        self.pool.factory.assert_called_once_with("alternate", "high")
        self.assertEqual(worker["status"], "completed")
        self.assertEqual(worker["limits"], {"turns": 1, "tokens": 12_000, "seconds": 5})
        self.assertEqual(worker["turns"], 1)
        self.assertFalse(worker["write"])
        offered = self.pool.factory.return_value.await_args.args[1]
        self.assertNotIn("create_file", {tool["function"]["name"] for tool in offered})

    async def test_write_proposal_persists_across_resume_and_discard(self):
        self.pool.factory.return_value = AsyncMock(
            side_effect=[
                _tool(
                    "create_file", path="proposal.txt", content="Proposed content.\n"
                ),
                {"content": "Added proposal.txt."},
            ]
        )
        key = self.pool.start("Stage a proposal")
        worker = await self.wait(key)
        self.assertEqual(worker["status"], "review", worker)
        self.assertEqual(worker["paths"], ["proposal.txt"])
        self.assertFalse((self.parent / "proposal.txt").exists())
        self.assertEqual(self.worktrees(), {self.parent})
        self.pool.factory.assert_called_once_with("current", "low")

        saved = self.pool.proposal(key)
        self.assertIn("+Proposed content.\n", saved.diff)
        other_grant = self.store.new("project", "other", [])
        with self.assertRaisesRegex(ValueError, "Choose an ID"):
            self.make_pool(other_grant).proposal(key)

        resumed_grant = self.store.refresh(self.grant["session_id"])
        resumed = self.make_pool(resumed_grant)
        self.assertEqual(resumed.proposal(key), saved)
        resumed.discard(key)
        with self.assertRaisesRegex(ValueError, "Choose an ID"):
            self.make_pool(resumed_grant).get(key)
        self.assertFalse((self.parent / "proposal.txt").exists())
