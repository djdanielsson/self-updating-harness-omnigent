"""Exercise isolated worker proposals with real Git repositories and file checkpoints."""

import json
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from harness2.worker_changes import (
    WorkerCheckout,
    apply_proposal,
    deserialize_proposal,
    serialize_proposal,
)
from harness2.workspace import WorkspaceTools


class WorkerChangesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.parent = self.root / "parent"
        self.parent.mkdir()
        self.workspace = self.parent / "project"
        self.workspace.mkdir()
        self.write(self.workspace, "edit.txt", "baseline\n")
        self.write(self.workspace, "nested/delete.txt", "delete this\n")
        self.write(self.workspace, "nested/keep.txt", "keep this\n")
        self.write(self.parent, "outside.txt", "outside\n")
        self.write(self.parent, ".gitignore", "*.ignored\n")
        self.git("init", "-q")
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "fixture",
        )
        self.head = self.git("rev-parse", "HEAD")
        state = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")})
        state.start()
        self.addCleanup(state.stop)

    def write(self, root, name, content):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.parent,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def worker(self):
        checkout = WorkerCheckout.create(self.workspace)
        self.addCleanup(checkout.close)
        return checkout

    def tools(self, **kwargs):
        return WorkspaceTools(
            workspace=self.workspace,
            catalog={},
            session=None,
            allow_write=True,
            checkpoint_dir=self.root / "checkpoints",
            **kwargs,
        )

    async def test_review_after_cleanup_and_atomically_undo_nested_changes(self):
        worker = self.worker()
        self.write(worker.workspace, "edit.txt", "worker text\n")
        (worker.workspace / "nested/delete.txt").unlink()
        self.write(worker.workspace, "nested/add.txt", "nested file\n")
        self.write(worker.workspace, "new/deep/add.txt", "new file\n")
        self.write(worker.workspace, "new/deep/second.txt", "new file\n")
        self.write(worker.workspace, "generated.ignored", "ignore\n")
        self.write(worker.workspace.parent, "outside.txt", "worker only\n")

        snapshot = worker.changes()
        self.assertEqual(
            snapshot.paths,
            [
                "edit.txt",
                "nested/add.txt",
                "nested/delete.txt",
                "new/deep/add.txt",
                "new/deep/second.txt",
            ],
        )
        self.assertIn("-baseline\n+worker text\n", snapshot.diff)
        self.assertIn("Created directory new/deep/", snapshot.diff)
        self.assertIn("-delete this", snapshot.diff)
        self.assertEqual(len(snapshot.digest), 64)
        self.assertEqual((self.workspace / "edit.txt").read_text(), "baseline\n")
        encoded = json.loads(json.dumps(serialize_proposal(snapshot)))
        worker.close()
        self.assertFalse(worker.workspace.parent.exists())
        restored = deserialize_proposal(encoded)
        self.assertEqual(restored, snapshot)

        self.write(self.workspace, "unrelated.txt", "unrelated\n")
        guard_calls = []

        @contextmanager
        def guard():
            guard_calls.append("entered")
            yield

        tools = self.tools(write_guard=guard)
        self.assertEqual(apply_proposal(restored, tools), snapshot.paths)
        self.assertEqual(guard_calls, ["entered"])
        self.assertEqual((self.workspace / "edit.txt").read_text(), "worker text\n")
        self.assertEqual(
            (self.workspace / "new/deep/add.txt").read_text(), "new file\n"
        )
        self.assertFalse((self.workspace / "nested/delete.txt").exists())
        self.assertEqual((self.parent / "outside.txt").read_text(), "outside\n")
        self.assertEqual((self.workspace / "unrelated.txt").read_text(), "unrelated\n")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
        self.assertEqual(self.git("diff", "--cached"), "")
        self.assertIn("+worker text", await self.tools().changes())
        await self.tools().undo()
        self.assertFalse((self.workspace / "new").exists())
        self.assertFalse((self.workspace / "nested/add.txt").exists())
        self.assertEqual(
            (self.workspace / "nested/delete.txt").read_text(), "delete this\n"
        )
        self.assertEqual((self.workspace / "edit.txt").read_text(), "baseline\n")

    async def test_conflict_leaves_parent_and_checkpoint_unchanged(self):
        self.write(self.workspace, "edit.txt", "parent text\n")
        worker = self.worker()
        self.assertEqual((worker.workspace / "edit.txt").read_text(), "baseline\n")
        self.write(worker.workspace, "edit.txt", "worker text\n")
        self.write(worker.workspace, "new/child.txt", "added\n")
        proposal = worker.changes()
        tools = self.tools()
        with self.assertRaisesRegex(ValueError, "base changed"):
            worker.apply(proposal, tools)
        self.assertFalse((self.workspace / "new").exists())
        self.assertEqual((self.workspace / "edit.txt").read_text(), "parent text\n")
        self.assertEqual(await tools.undo(), "No workspace changes to undo.")
        self.write(self.workspace, "edit.txt", "baseline\n")
        self.write(self.workspace, "new/unrelated.txt", "parent addition\n")
        with self.assertRaisesRegex(ValueError, "changed since checkpoint"):
            worker.apply(proposal, tools)
        self.assertFalse((self.workspace / "new/child.txt").exists())

    async def test_undo_conflict_keeps_every_applied_path(self):
        worker = self.worker()
        self.write(worker.workspace, "edit.txt", "edited\n")
        self.write(worker.workspace, "new/deep/file.txt", "new\n")
        tools = self.tools()
        worker.apply(worker.changes(), tools)
        unexpected = self.write(self.workspace, "new/unrelated.txt", "keep\n")
        with self.assertRaisesRegex(ValueError, "not empty"):
            await tools.undo()
        self.assertEqual((self.workspace / "edit.txt").read_text(), "edited\n")
        self.assertTrue((self.workspace / "new/deep/file.txt").is_file())
        self.assertTrue(unexpected.is_file())

    def test_parallel_workers_and_readonly_parent(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = tuple(pool.map(lambda _: self.worker(), range(2)))
        self.assertNotEqual(first.workspace, second.workspace)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=first.workspace), self.head)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=second.workspace), self.head)
        self.write(first.workspace, "edit.txt", "first\n")
        self.write(second.workspace, "edit.txt", "second\n")
        first.close()
        proposal = second.changes()
        self.assertIn("+second", proposal.diff)
        readonly = WorkspaceTools(workspace=self.workspace, catalog={}, session=None)
        with self.assertRaisesRegex(ValueError, "writes are disabled"):
            apply_proposal(proposal, readonly)
        self.assertEqual((self.workspace / "edit.txt").read_text(), "baseline\n")

    def test_proposal_rejects_tampering_or_unsafe_worker_and_parent_paths(self):
        worker = self.worker()
        self.write(worker.workspace, "nested/add.txt", "new\n")
        proposal = worker.changes()
        encoded = serialize_proposal(proposal)
        encoded["changes"][0][2][1] = "tampered\n"
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            deserialize_proposal(encoded)

        (worker.workspace / "new.txt").symlink_to(self.workspace / "edit.txt")
        with self.assertRaisesRegex(ValueError, "regular file"):
            worker.changes()
        (worker.workspace / "new.txt").unlink()

        nested = self.workspace / "nested"
        nested.rename(self.root / "existing")
        nested.symlink_to(self.root / "existing", target_is_directory=True)
        with self.assertRaises(ValueError):
            apply_proposal(proposal, self.tools())
        self.assertFalse((self.root / "existing/add.txt").exists())

    def test_checkout_and_status_disable_external_filters_and_hooks(self):
        self.write(self.parent, ".gitattributes", "*.txt filter=unsafe\n")
        self.git("add", ".gitattributes")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "attributes",
        )
        marker = self.root / "executed"
        hook = self.write(
            self.root, "hooks/post-checkout", f"#!/bin/sh\ntouch '{marker}'\n"
        )
        hook.chmod(0o755)
        self.git("config", "core.hooksPath", str(hook.parent))
        for key in ("clean", "smudge", "process"):
            self.git("config", f"filter.unsafe.{key}", f"touch '{marker}'")
        self.git("config", "filter.unsafe.required", "true")
        worker = self.worker()
        self.write(worker.workspace, "edit.txt", "new\n")
        self.assertEqual(worker.changes().paths, ["edit.txt"])
        self.assertFalse(marker.exists())
