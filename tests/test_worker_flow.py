"""End-to-end worker dispatch, scoped review and operator control in the TUI."""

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
from harness2.store import Store
from harness2.tui import HarnessApp


class WorkerFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = root / "repo"
        self.repo.mkdir()
        url = f"sqlite:///{root / 'state.sqlite'}"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "XDG_STATE_HOME": str(root / "state"),
                    "XDG_CONFIG_HOME": str(root / "config"),
                    "H2_DATABASE_URL": url,
                    "H2_CONTEXT_WINDOW": "64000",
                },
            )
        )
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.email=test@example.org",
                "-c",
                "user.name=Test",
                "commit",
                "-qm",
                "initial",
                "--allow-empty",
            ],
            cwd=self.repo,
            check=True,
        )
        args = make_parser().parse_args(
            [
                "tui",
                "--session",
                "one",
                "--write",
                "--workers",
                "2",
                "--project",
                "app",
                "--workspace",
                str(self.repo),
                "--model",
                "fixture",
                "--base-url",
                "https://example.invalid/v1",
            ]
        )
        self.store = Store(url)
        self.addCleanup(self.store.close)
        self.app = HarnessApp(args, self.store)
        self.path = self.repo / "added.txt"
        self.worker = AsyncMock(
            side_effect=[
                _tool("create_file", path="added.txt", content="proposed\n"),
                {"content": "Added a file."},
            ]
        )
        self.worker.last_usage = {"prompt_tokens": 250, "completion_tokens": 10}
        self.enterContext(
            patch.object(self.app, "_make_model", return_value=self.worker)
        )

    async def send(self, pilot, prompt, approval=None):
        app = self.app
        app.enter_text(prompt)
        await pilot.pause()
        app.submit()
        async with asyncio.timeout(8):
            if approval is not None:
                while app.job and app.approval is None:
                    await pilot.pause(0.02)
                self.assertIsNotNone(app.approval)
                self.assertFalse(app.scoped_prompt)
                app.enter_text(approval)
                app.submit()
            while app.job:
                await pilot.pause(0.02)
        await pilot.pause()

    async def test_operator_launch_review_resume_and_merge(self):
        app = self.app
        async with app.run_test() as pilot:
            await self.send(pilot, "/tasks add Write a note")
            await self.send(pilot, "/worker --tokens 32000 --item 1")
            pool = app.tools.workers
            (key,) = pool.jobs
            job = await pool.wait(key)
            self.assertEqual(job["task"], "Write a note")
            self.assertEqual(job["status"], "review", job)
            self.assertIn("/review", str(app.worker_rows[key].render()))
            self.assertFalse(self.path.exists())
            await self.send(pilot, f"/review {key}")
            await self.send(pilot, f"/merge {key}", "session")
            self.assertFalse(self.path.exists())
            await self.send(pilot, "/new --session two")
            self.assertFalse(app.tools.workers.jobs)
            self.assertIn(
                "one", [row["session_id"] for row in app.tools.workers.picker("app")]
            )
            await self.send(pilot, "/resume one")
            self.assertEqual(app.tools.workers.get(key)["status"], "review")
            await self.send(pilot, f"/merge {key}", "allow")
            self.assertEqual(self.path.read_text(), "proposed\n")
            self.assertEqual(app.tools.workers.get(key)["status"], "merged")
            await self.send(pilot, "/undo")
            self.assertFalse(self.path.exists())
            await self.send(pilot, "/clear")
            self.assertFalse(app.tools.workers.jobs)

    async def test_model_wait_review_approval_and_context_accounting(self):
        app = self.app
        events = []
        key = None

        async def parent(messages, tools):
            nonlocal key
            events.append(messages[-1]["content"])
            match len(events):
                case 1:
                    return _tool("start_worker", task="Add a note")
                case 2:
                    key = json.loads(events[-1])["id"]
                    return _tool("worker_status", id=key, wait=True)
                case 3:
                    return _tool("merge_worker", id=key, digest="wrong")
                case 4:
                    return _tool("review_worker", id=key)
                case 5:
                    return _tool(
                        "merge_worker", id=key, digest=json.loads(events[-1])["digest"]
                    )
                case _:
                    return {"content": "Done."}

        model = AsyncMock(side_effect=parent)
        model.last_usage = {"prompt_tokens": 1000, "completion_tokens": 20}
        async with app.run_test(size=(115, 32)) as pilot:
            with patch.object(app, "make_model", return_value=model):
                await self.send(pilot, "Change the code", "allow")
            self.assertEqual(len(events), 6, events)
            self.assertEqual(json.loads(events[2])["status"], "review")
            self.assertIn("error", json.loads(events[3]))
            self.assertIn("+proposed", json.loads(events[4])["diff"])
            self.assertEqual(json.loads(events[5])["merged"], ["added.txt"])
            self.assertEqual(self.path.read_text(), "proposed\n")
            self.assertEqual(app.context_usage.reported_tokens, 1000)
            self.assertEqual(app.tools.journal.data["usage"]["prompt_tokens"], 6500)
            await self.send(pilot, "/rewind 0", "allow")
            self.assertFalse(self.path.exists())

    async def test_unread_results_return_to_parent_before_final_answer(self):
        app = self.app
        model = AsyncMock(
            side_effect=[
                _tool("start_worker", task="Add a note"),
                {"content": "Premature."},
                {"content": "Ready for review."},
            ]
        )
        async with app.run_test() as pilot:
            with patch.object(app, "make_model", return_value=model):
                await self.send(pilot, "Delegate")
            self.assertEqual(model.await_count, 3)
            self.assertIn("Added a file.", str(model.await_args.args[0]))
            self.assertFalse(self.path.exists())
            self.assertEqual(app.conversation.turns[-1]["answer"], "Ready for review.")

    async def test_can_steer_and_cancel_while_parent_waits(self):
        app = self.app
        started = asyncio.Event()

        async def slow(*args):
            started.set()
            await asyncio.Event().wait()

        self.worker.side_effect = slow

        async def parent(messages, tools):
            if messages[-1]["role"] != "tool":
                return _tool("start_worker", task="Slow assignment")
            data = json.loads(messages[-1]["content"])
            if "status" not in data:
                return _tool("worker_status", id=data["id"], wait=True)
            return {"content": data["status"]}

        async with app.run_test() as pilot:
            with patch.object(
                app, "make_model", return_value=AsyncMock(side_effect=parent)
            ):
                app.enter_text("Start now")
                app.submit()
                async with asyncio.timeout(8):
                    await started.wait()
                    pool = app.tools.workers
                    (key,) = pool.running
                    app.enter_text(f"/tell {key} skip the README")
                    app.submit()
                    self.assertEqual(list(pool.inbox[key]), ["skip the README"])
                    app.enter_text(f"/cancel {key}")
                    app.submit()
                    while app.job:
                        await pilot.pause(0.02)
                    self.assertFalse(pool.running)
                    self.assertEqual(app.conversation.turns[-1]["answer"], "cancelled")
