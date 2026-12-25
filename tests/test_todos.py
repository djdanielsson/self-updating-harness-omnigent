"""Session todo tool and interactive progress tracking."""

import asyncio
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

from harness2.cli import make_parser
from harness2.demo import _tool
from harness2.runtime import _tool_output
from harness2.standalone import run_task
from harness2.store import Store
from harness2.todos import TodoList
from harness2.tui import HarnessApp


class TodoTests(unittest.TestCase):
    def test_validation_and_numbering(self):
        board = TodoList()
        self.assertEqual(board.todo({"action": "list"})["items"], [])
        for text in ("one", "two"):
            board.todo({"action": "add", "text": text})
        board.todo({"action": "start", "item": 2})
        board.todo({"action": "remove", "item": 1})
        current = board.todo({"action": "edit", "item": 1, "text": "changed"})
        self.assertEqual(
            current["items"], [{"item": 1, "text": "changed", "status": "in_progress"}]
        )
        for invalid in [
            {},
            {"action": "clear"},
            {"action": "done", "item": True},
            {"action": "list", "item": 0},
            {"action": "done", "item": 2},
            {"action": "start", "item": "1"},
            {"action": "remove", "item": 1, "text": "x"},
            {"action": "add", "text": None},
            {"action": "add", "text": "x" * 241},
            {"action": "edit", "item": 1, "text": "  "},
            {"action": "edit", "item": 1, "text": "line\nbreak"},
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                board.todo(invalid)
            self.assertEqual(board.snapshot(), current)
        self.assertEqual(board.todo({"action": "done", "item": 1})["completed"], 1)
        self.assertIn("All done", board.progress())
        self.assertEqual(
            board.todo({"action": "open", "item": 1})["items"][0]["status"], "pending"
        )

    def test_batch_add_is_atomic(self):
        board = TodoList()
        board.todo({"action": "add", "texts": ["Check", "Fix", "Verify"]})
        before = board.snapshot()
        self.assertEqual(before["total"], 3)
        for texts in ([], "bad", ["Valid", None], ["too many"] * 30):
            with self.assertRaises(ValueError):
                board.todo({"action": "add", "texts": texts})
            self.assertEqual(board.snapshot(), before)

    def test_large_unicode_list_remains_readable(self):
        board = TodoList()
        for n in range(32):
            result = board.todo({"action": "add", "text": str(n) + "🌲" * 230})
            self.assertEqual(result["items"][-1]["item"], n + 1)
        with self.assertRaises(ValueError):
            board.todo({"action": "add", "text": "overflow"})
        seen = []
        page = {"next_item": 1}
        while "next_item" in page:
            page = json.loads(
                _tool_output(board.todo({"action": "list", "item": page["next_item"]}))
            )
            seen.extend(page["items"])
        self.assertEqual(seen, board.snapshot(bounded=False)["items"])


class TodoSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.work = root / "repo"
        self.work.mkdir()
        url = f"sqlite:///{root / 'state.db'}"
        self.enterContext(
            patch.dict(
                os.environ,
                {"H2_DATABASE_URL": url, "XDG_CONFIG_HOME": str(root / "config")},
            )
        )
        self.store = Store(url)
        self.addCleanup(self.store.close)
        self.options = [
            "--project",
            "app",
            "--workspace",
            str(self.work),
            "--base-url",
            "https://example.invalid/v1",
            "--model",
            "fixture",
        ]

    def app(self):
        return HarnessApp(
            make_parser().parse_args(["tui", "--session", "one", *self.options]),
            self.store,
        )

    async def send(self, app, pilot, command):
        app.enter_text(command)
        await pilot.pause()
        app.submit()
        async with asyncio.timeout(6):
            while app.job:
                await pilot.pause(0.02)
        await pilot.pause()

    async def test_cli_default_tool_persists_across_resume(self):
        def run_args(*args):
            return make_parser().parse_args(
                ["run", "Track the fix", "--json", *self.options, *args]
            )

        model = AsyncMock(
            side_effect=[
                _tool("todo", action="add", text="Verify the fix"),
                _tool("todo", action="start", item=1),
                {"content": "Working."},
                _tool("todo", action="done", item=1),
                {"content": "Verified."},
            ]
        )
        model.last_usage = None
        output = io.StringIO()
        with (
            patch("harness2.provider.ChatModel", return_value=model),
            redirect_stdout(output),
        ):
            for flag in ("--session", "--resume"):
                self.assertTrue(await run_task(run_args(flag, "one"), self.store))
        names = {s["function"]["name"] for s in model.await_args_list[0].args[1]}
        self.assertIn("todo", names)
        self.assertFalse(names & {"create_file", "shell", "update_plan"})
        first, second = map(json.loads, output.getvalue().splitlines())
        self.assertEqual(first["todos"]["items"][0]["status"], "in_progress")
        self.assertIn("[>] Verify the fix", str(model.await_args_list[3].args[0]))
        self.assertIn("[x] Verify the fix", str(model.await_args_list[4].args[0][1]))
        self.assertEqual(second["todos"]["completed"], 1)
        self.assertEqual(list(self.work.iterdir()), [])

    async def test_terminal_and_planning_share_one_checklist(self):
        app = self.app()
        async with app.run_test() as pilot:
            row = app.query_one("#todos")
            self.assertFalse(row.display)
            app.enter_text("/to")
            await pilot.pause()
            self.assertTrue(app.choices)
            # Submit before the composer receives the second change notification.
            app.enter_text("/todo add Verify the CLI")
            app.submit()
            async with asyncio.timeout(5):
                while app.job:
                    await pilot.pause(0.02)
            self.assertIn("Next 1", str(row.render()))
            await self.send(app, pilot, "/tasks start 1")
            self.assertIn("Doing 1", str(row.render()))
            await self.send(app, pilot, "/new --session other")
            self.assertFalse(row.display)
            app.open_sessions()
            self.assertIn("one", app.selector.options)
            app.close_selector()
            await self.send(app, pilot, "/resume one")
            self.assertIn("Doing 1", str(row.render()))
            await self.send(app, pilot, "/plan on")
            names = {tool["function"]["name"] for tool in app.tools.schemas()}
            self.assertIn("todo", names)
            self.assertNotIn("shell", names)
            await app.tools.call(
                "update_plan",
                {
                    "items": [
                        {"text": "Verify the CLI", "done": False},
                        {"text": "Fix docs", "done": False},
                    ]
                },
            )
            self.assertIn("[>] Verify the CLI", app.tools.plan.render())
            await self.send(app, pilot, "/plan off")
            await self.send(app, pilot, "/todo done 1")
            self.assertIn("1/2", str(row.render()))
            await self.send(app, pilot, "/tasks remove 2")
            self.assertIn("All done", str(row.render()))
            await self.send(app, pilot, "/clear")
            self.assertFalse(row.display)

    async def test_model_updates_visible_during_turn(self):
        app = self.app()
        waiting = asyncio.Event()
        release = asyncio.Event()

        async def reply(messages, tools):
            if sum(m["role"] == "tool" for m in messages) == 1:
                return _tool("todo", action="start", item=1)
            if messages[-1]["role"] == "tool":
                waiting.set()
                await release.wait()
                return {"content": "Added."}
            return _tool("todo", action="add", text="Check [red] markup")

        async with app.run_test() as pilot:
            with patch.object(
                app, "make_model", return_value=AsyncMock(side_effect=reply)
            ):
                app.enter_text("Add a todo")
                app.submit()
                try:
                    async with asyncio.timeout(5):
                        await waiting.wait()
                    self.assertIn(
                        "Check [red] markup", str(app.query_one("#todos").render())
                    )
                    self.assertEqual(len(app.query(".todo-list")), 1)
                    app.enter_text("/todo")
                    app.submit()
                    await pilot.pause()
                    self.assertIn(
                        "1. [>] Check [red] markup", str(app.chat.children[-1].render())
                    )
                    self.assertFalse(app.queue)
                finally:
                    release.set()
                async with asyncio.timeout(5):
                    while app.job:
                        await pilot.pause(0.02)
