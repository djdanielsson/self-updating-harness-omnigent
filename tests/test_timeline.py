"""Exercise conversation checkpoints and isolated worktrees with durable stores."""

import json
import os
import subprocess
import unittest
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from harness2.journal import Journal
from harness2.sessions import LocalSession
from harness2.store import Store
from harness2.timeline import (
    clear_session,
    fork_session,
    rewind_session,
    workspace_write_guard,
)
from harness2.workspace import WorkspaceTools
from harness2.workspace_history import MAX_UNDO_STEPS
from harness2.worktrees import session_workspace


class TimelineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.store = Store(f"sqlite:///{self.root / 'store.db'}")
        self.addCleanup(self.store.close)
        self.grant = self.store.new("project", "source", [])
        self.journal = Journal(self.store, self.grant)
        self.files = self.bind_files(self.grant)

    def bind_files(self, grant, *, workspace=None, writable=True):
        return WorkspaceTools(
            workspace=workspace or self.workspace,
            catalog={},
            session=LocalSession(self.store, grant),
            allow_write=writable,
            checkpoint_dir=self.root / "checkpoints",
            write_guard=lambda: workspace_write_guard(self.store, grant),
        )

    def begin(self, seq, *, legacy=False):
        self.files.begin_turn(seq)
        self.journal.start(
            f"Prompt {seq}", seq, workspace=None if legacy else str(self.workspace)
        )

    async def act(self, name, **args):
        record = self.journal.before(
            {
                "id": f"call-{len(self.journal.data['tools'])}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        )
        result = await self.files.call(name, args)
        self.journal.after(record, json.dumps(result))
        return result

    def finish(self, status="completed"):
        self.journal.finish({"status": status, "text": "Answer"})
        self.files.end_turn()

    async def test_fork_copies_the_transcript_prefix_and_completed_tool_context(self):
        for seq in range(1, 4):
            self.begin(seq)
            await self.act("list_files")
            self.finish()
        self.store.compact_chat("source", self.journal.generation, 2, "Two prompts")
        self.store.set_model_settings("source", "model")
        fork = fork_session(self.store, self.journal, "fork", through=1)
        chat = self.store.chat("fork")
        self.assertEqual([turn["seq"] for turn in chat["turns"]], [1])
        self.assertEqual((chat["summary"], chat["through"]), ("", 0))
        self.assertEqual(self.store.chat("source")["summary"], "Two prompts")
        self.assertEqual(self.store.model_settings("fork")["model"], "model")
        context = Journal(self.store, fork).context(chat["turns"], 0)
        self.assertEqual(
            [message["role"] for message in context],
            ["user", "assistant", "tool", "assistant"],
        )
        with self.assertRaisesRegex(ValueError, "completed"):
            fork_session(self.store, self.journal, "invalid-fork", through=4)

    async def test_rewind_restores_files_and_discards_later_and_interrupted_turns(self):
        self.begin(1)
        await self.act("create_file", path="retained", content="before")
        self.finish()
        self.begin(2)
        await self.act("mkdir", path="new")
        await self.act(
            "move_file",
            path="retained",
            destination="new/moved",
            expected_digest=sha256(b"before").hexdigest(),
        )
        self.finish()
        self.begin(3)
        await self.act("create_file", path="interrupted", content="temporary")
        self.finish("blocked")
        (self.workspace / "external").write_text("untracked")
        refreshed = self.store.refresh("source")
        journal = Journal(self.store, refreshed)
        files = self.bind_files(refreshed)

        self.assertEqual(
            await rewind_session(self.store, journal, files, 1, expected_count=2), 3
        )
        self.assertFalse(journal.interrupted)
        self.assertEqual(self.store.chat("source")["count"], 1)
        self.assertEqual((self.workspace / "retained").read_text(), "before")
        self.assertEqual((self.workspace / "external").read_text(), "untracked")
        self.assertFalse((self.workspace / "new").exists())
        self.assertFalse((self.workspace / "interrupted").exists())

    async def test_conflict_rolls_back_the_entire_rewind(self):
        self.begin(1)
        self.finish()
        self.begin(2)
        await self.act("mkdir", path="new")
        await self.act("create_file", path="new/agent", content="work")
        self.finish()
        (self.workspace / "new/external").write_text("keep")
        agent_file = self.workspace / "new/agent"
        inode = agent_file.stat().st_ino
        with self.assertRaisesRegex(ValueError, "not empty"):
            await rewind_session(
                self.store, self.journal, self.files, 1, expected_count=2
            )
        self.assertEqual(self.store.chat("source")["count"], 2)
        self.assertEqual(agent_file.read_text(), "work")
        self.assertEqual(agent_file.stat().st_ino, inode)
        self.assertEqual((self.workspace / "new/external").read_text(), "keep")

    async def test_failed_database_transaction_restores_workspace_and_checkpoints(self):
        self.begin(1)
        self.finish()
        self.begin(2)
        await self.act("create_file", path="agent", content="work")
        self.finish()
        write = self.store.write

        @contextmanager
        def fail_commit():
            with write() as db:
                yield db
                raise RuntimeError("commit failed")

        with (
            patch.object(self.store, "write", fail_commit),
            self.assertRaisesRegex(RuntimeError, "commit failed"),
        ):
            await rewind_session(
                self.store, self.journal, self.files, 1, expected_count=2
            )
        self.assertEqual(self.store.chat("source")["count"], 2)
        self.assertEqual((self.workspace / "agent").read_text(), "work")
        self.assertEqual(
            await rewind_session(
                self.store, self.journal, self.files, 1, expected_count=2
            ),
            1,
        )
        self.assertFalse((self.workspace / "agent").exists())

    async def test_rewind_refuses_missing_or_expired_checkpoints(self):
        self.begin(1)
        self.finish()
        self.begin(2)
        for index in range(MAX_UNDO_STEPS + 1):
            await self.act("create_file", path=f"file{index}", content="work")
        self.finish()
        with self.assertRaisesRegex(ValueError, "expired"):
            await rewind_session(
                self.store, self.journal, self.files, 1, expected_count=2
            )
        (self.root / "checkpoints/history.json").unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            await rewind_session(
                self.store, self.journal, self.files, 1, expected_count=2
            )
        self.assertEqual(self.store.chat("source")["count"], 2)
        self.assertTrue((self.workspace / "file0").exists())

    async def test_clear_keeps_files_and_starts_a_new_checkpoint_sequence(self):
        self.begin(1)
        await self.act("create_file", path="previous", content="keep")
        self.finish()
        await clear_session(self.store, self.journal, self.files)
        self.assertEqual(self.store.chat("source")["count"], 0)
        self.begin(1)
        await self.act("create_file", path="current", content="discard")
        self.finish()
        await rewind_session(self.store, self.journal, self.files, 0, expected_count=1)
        self.assertFalse((self.workspace / "current").exists())
        self.assertEqual((self.workspace / "previous").read_text(), "keep")
        self.assertIn("previous", await self.files.undo())


class WorktreeTests(unittest.TestCase):
    def test_detached_worktrees_are_isolated_and_restored_on_resume(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        repo = root / "repo"
        repo.mkdir()

        def git(*args, workdir=repo):
            return subprocess.run(
                ["git", *args], cwd=workdir, check=True, capture_output=True, text=True
            ).stdout.strip()

        self.enterContext(
            patch.dict(os.environ, {"XDG_STATE_HOME": str(root / "state")})
        )
        git("init", "-q")
        (repo / "tracked").write_text("baseline")
        git("add", "tracked")
        git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "baseline",
        )
        (repo / "tracked").write_text("local edits")
        (repo / "untracked").write_text("local data")
        store = Store(f"sqlite:///{root / 'store.db'}")
        self.addCleanup(store.close)
        store.new("project", "one", [])
        store.new("project", "two", [])
        self.assertEqual(session_workspace(store, "one", repo), repo)
        one = session_workspace(store, "one", repo, enabled=True)
        two = session_workspace(store, "two", repo, enabled=True)
        self.assertNotEqual(one, two)
        self.assertEqual(
            git("rev-parse", "HEAD", workdir=one), git("rev-parse", "HEAD")
        )
        self.assertEqual((one / "tracked").read_text(), "baseline")
        self.assertFalse((one / "untracked").exists())
        (one / "tracked").write_text("session edits")
        self.assertEqual(session_workspace(store, "one", repo), one)
        self.assertEqual((two / "tracked").read_text(), "baseline")
        self.assertEqual((repo / "tracked").read_text(), "local edits")
        git("worktree", "remove", str(two))
        with self.assertRaisesRegex(ValueError, "missing|changed"):
            session_workspace(store, "two", repo)
