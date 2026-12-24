"""Verify approvals, hooks, and conversation checkpoints for worker merges."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from harness2.cli import make_parser
from harness2.coding import CodingTools
from harness2.conversation import Conversation
from harness2.store import Store
from harness2.timeline import rewind_session
from harness2.worker_changes import WorkerCheckout
from harness2.worker_merge import merge
from harness2.worker_pool import WorkerPool


class WorkerMergeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "edit.txt").write_text("baseline\n")
        (self.workspace / "delete.txt").write_text("delete me\n")
        for args in (
            ["init", "--quiet"],
            ["add", "."],
            [
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-qm",
                "fixture",
            ],
        ):
            subprocess.run(["git", *args], cwd=self.workspace, check=True)
        db = f"sqlite:///{self.root / 'store.db'}"
        self.enterContext(
            patch.dict(
                os.environ,
                {"H2_DATABASE_URL": db, "XDG_STATE_HOME": str(self.root / "state")},
            )
        )
        self.store = Store(db)
        self.addCleanup(self.store.close)
        self.catalog = {name: ["true"] for name in ("guard", "batch", "after")}
        self.grant = self.store.new("project", "session", list(self.catalog))
        self.approve = AsyncMock(return_value=True)
        args = make_parser().parse_args(
            ["tui", "--workspace", str(self.workspace), "--write", "--model", "fixture"]
        )
        self.tools = CodingTools(
            args, self.store, self.grant, self.workspace, self.catalog, self.approve
        )
        self.conversation = Conversation(self.store, self.grant)
        self.pool = WorkerPool(self.tools)
        worker = WorkerCheckout.create(self.workspace)
        self.addCleanup(worker.close)
        (worker.workspace / "edit.txt").write_text("edited\n")
        (worker.workspace / "delete.txt").unlink()
        new = worker.workspace / "new"
        new.mkdir()
        (new / "file.txt").write_text("new\n")
        self.proposal = worker.changes()
        worker.close()
        job = {
            "id": "worker",
            "started": 1,
            "status": "review",
            "digest": self.proposal.digest,
        }
        self.pool._save(job, self.proposal)
        self.pool.jobs["worker"] = job

    async def hooks(self, specs):
        snapshot = await self.tools.snapshot()
        await self.tools.call(
            "propose_patch",
            {
                "patch": {
                    "schema": 1,
                    "base": snapshot["digest"],
                    "add_hooks": [
                        {
                            "id": f"hook-{index}",
                            "phase": phase,
                            "tool": tool,
                            "actions": [{"check": check}],
                        }
                        for index, (tool, phase, check) in enumerate(specs)
                    ],
                }
            },
        )

    async def test_manual_merge_rewinds_and_keeps_failed_hook_obligations(self):
        await self.hooks(
            [
                ("create_file", "before", "guard"),
                ("delete_file", "before", "guard"),
                ("mkdir", "before", "guard"),
                ("edit_file", "before", "guard"),
                ("edit_files", "before", "batch"),
                ("create_file", "after", "after"),
            ]
        )
        runs = []

        async def checks(names):
            runs.append(names)
            return [
                {"name": name, "ok": name != "after", "exit_code": int(name == "after")}
                for name in names
            ]

        self.tools.checks = checks
        result = await merge(self.pool, "worker", self.proposal, self.conversation)
        self.assertIn("Failed checks: after. Changes retained.", result["text"])
        self.assertIn("/undo", result["text"])
        self.assertEqual(runs, [["guard", "batch"], ["after"], ["after"]])
        self.assertEqual(self.tools.journal.pending_hooks, {"after"})
        self.assertEqual(self.conversation.count, 1)
        self.assertEqual(self.pool.get("worker")["status"], "merged")
        record = self.tools.journal.data["tools"][0]
        self.assertEqual(record["call"]["function"]["name"], "merge_worker")
        self.assertEqual(json.loads(record["result"])["merged"], self.proposal.paths)
        self.assertEqual((self.workspace / "edit.txt").read_text(), "edited\n")

        async def passing(names):
            return [{"name": name, "ok": True, "exit_code": 0} for name in names]

        self.tools.checks = passing
        await self.tools.verify()
        self.assertEqual(
            await rewind_session(
                self.store, self.tools.journal, self.tools.files, 0, expected_count=1
            ),
            1,
        )
        self.assertEqual((self.workspace / "edit.txt").read_text(), "baseline\n")
        self.assertTrue((self.workspace / "delete.txt").exists())
        self.assertFalse((self.workspace / "new").exists())

    async def test_permission_or_failed_before_hook_leaves_proposal_reviewable(self):
        self.approve.return_value = False
        result = await merge(self.pool, "worker", self.proposal, self.conversation)
        self.assertEqual(result, {"error": "Permission denied."})
        self.approve.assert_awaited_once_with(
            "merge_worker",
            {
                "id": "worker",
                "digest": self.proposal.digest,
                "paths": self.proposal.paths,
                "diff": self.proposal.diff,
            },
        )
        self.approve.return_value = True
        await self.hooks([("mkdir", "before", "guard")])
        self.tools.checks = AsyncMock(
            return_value=[{"name": "guard", "ok": False, "exit_code": 1}]
        )
        result = await merge(self.pool, "worker", self.proposal, self.conversation)
        self.assertIn("Before-hook blocked", result["text"])
        self.assertEqual(self.pool.proposal("worker"), self.proposal)
        self.assertEqual(self.tools.journal.pending_hooks, {"guard"})
        self.assertEqual(self.conversation.count, 0)
        self.assertFalse((self.workspace / "new").exists())
