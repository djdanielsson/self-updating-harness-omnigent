"""Exercise terminal interactions against real session state without provider keys."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from harness2.cli import make_parser
from harness2.demo import _tool
from harness2.engine import baseline, digest
from harness2.store import Store
from harness2.tui import HarnessApp


class TerminalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        db = f"sqlite:///{temp.name}/state.db"
        self.enterContext(patch.dict(os.environ, {"H2_DATABASE_URL": db}))
        self.store = Store(db)
        self.addCleanup(self.store.close)
        workspace = Path(temp.name) / "checkout"
        workspace.mkdir()
        args = make_parser().parse_args(
            [
                "tui",
                "--project",
                "app",
                "--session",
                "first",
                "--workspace",
                str(workspace),
                "--base-url",
                "https://model.invalid/v1",
                "--model",
                "fixture",
            ]
        )
        self.app = HarnessApp(args, self.store)

    async def send(self, pilot, message):
        self.app.enter_text(message)
        await pilot.pause()
        await pilot.press("enter")
        async with asyncio.timeout(5):
            while self.app.job:
                await pilot.pause(0.02)
        await pilot.pause()
        self.assertFalse(self.app.editor.text)

    async def test_conversation_and_harness_lifecycle(self):
        model = AsyncMock(
            side_effect=[
                _tool(
                    "propose_patch",
                    patch={
                        "base": digest(baseline()),
                        "schema": 1,
                        "policy": {"guidance": "Run pytest."},
                    },
                ),
                {"content": "**Saved in the draft.**"},
                {"content": "Second answer."},
                {"content": "Clean."},
            ]
        )
        app = self.app
        with patch("harness2.tui.ChatModel", return_value=model) as provider:
            async with app.run_test(size=(86, 24)) as pilot:
                await self.send(pilot, "Learn a guideline")
                self.assertTrue(provider.call_args.kwargs["on_delta"])
                self.assertEqual(app.snapshot["draft_sequence"], 1)
                self.assertEqual(len(app.query("Markdown")), 1)
                await self.send(pilot, "What did you learn?")
                self.assertIn(
                    {"role": "user", "content": "Learn a guideline"},
                    model.await_args.args[0],
                )
                await self.send(pilot, "/diff")
                await self.send(pilot, "/save green")
                await self.send(pilot, "/promote green")
                self.assertEqual(self.store.head("app")["name"], "green")
                self.assertEqual(app.snapshot["version"], "baseline")
                await self.send(pilot, "/new")
                self.assertEqual(app.snapshot["version"], "green")
                self.assertFalse(app.history)
                self.assertFalse(app.prompts)
                await self.send(pilot, "/clean")
                self.assertEqual(app.snapshot["spec"], baseline())
                await self.send(pilot, "Start fresh")
                self.assertEqual(len(model.await_args.args[0]), 2)
                await self.send(pilot, "/resume first")
                self.assertEqual(
                    app.snapshot["spec"]["policy"]["guidance"], "Run pytest."
                )
                self.assertEqual(len(app.history), 4)
                self.assertEqual(app.history[-1]["content"], "Second answer.")
                self.assertEqual(len(app.query("Markdown")), 2)

    async def test_search_pick_new_and_cancel(self):
        app = self.app
        with patch(
            "harness2.tui.ChatModel",
            return_value=AsyncMock(return_value={"content": "ack"}),
        ):
            async with app.run_test() as pilot:
                await self.send(pilot, "Citrus cakes")
                await pilot.press("ctrl+n")
                await pilot.pause()
                self.assertNotEqual(app.snapshot["session_id"], "first")
                self.assertFalse(app.history)
                await self.send(pilot, "Dinner plan")
                await pilot.press("a", "ctrl+r")
                self.assertEqual(len(app.choices), 2)
                await pilot.press("escape")
                self.assertEqual(app.editor.text, "a")
                await self.send(pilot, "/resume")
                await pilot.press("c", "i", "t")
                self.assertEqual(app.choices, ["first"])
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(app.snapshot["session_id"], "first")
                self.assertEqual(app.history[0]["content"], "Citrus cakes")
                await self.send(pilot, "/new --session named")
                self.assertEqual(app.snapshot["session_id"], "named")
                self.assertFalse(app.history)

    async def test_compression_restores_after_restart_and_clear(self):
        app = self.app
        model = AsyncMock(
            side_effect=[
                {"content": "one"},
                {"content": "two"},
                {"content": "A short note."},
                {"content": "three"},
            ]
        )
        with patch("harness2.tui.ChatModel", return_value=model):
            async with app.run_test() as pilot:
                await self.send(pilot, "Original task")
                await self.send(pilot, "Follow-up")
                await self.send(pilot, "/compress preserve filenames")
                self.assertEqual(model.await_args.args[1], [])
                self.assertIn(
                    "preserve filenames", model.await_args.args[0][-1]["content"]
                )
                self.assertEqual(app.conversation.summary, "A short note.")
                self.assertEqual(len(app.history), 2)
                self.assertEqual(len(app.query("Markdown")), 2)
            app.args.session = None
            app.args.resume = "first"
            self.app = app = HarnessApp(app.args, self.store)
            async with app.run_test() as pilot:
                self.assertEqual(len(app.query("Markdown")), 2)
                await self.send(pilot, "Continue")
                messages = model.await_args.args[0]
                self.assertIn("A short note.", messages[1]["content"])
                self.assertEqual(
                    [m["content"] for m in messages[2:]],
                    ["Follow-up", "two", "Continue"],
                )
                self.assertEqual(self.store.chat("first")["count"], 3)
                await self.send(pilot, "/clear")
                self.assertFalse(app.history)
                self.assertFalse(app.conversation.summary)
                self.assertEqual(self.store.chat("first")["count"], 0)

    async def test_older_transcript_and_automatic_compression(self):
        app = self.app
        for n in range(32):
            self.store.append_turn("first", 1, f"Question {n}", f"Reply {n}")
        app.args.auto_compact = True
        model = AsyncMock(
            side_effect=[
                {"content": "First page."},
                {"content": "All earlier decisions."},
                {"content": "Next."},
            ]
        )
        with patch("harness2.tui.ChatModel", return_value=model):
            async with app.run_test() as pilot:
                await self.send(pilot, "/resume first")
                self.assertEqual(app.earliest, 3)
                await self.send(pilot, "/older")
                self.assertEqual(app.earliest, 1)
                self.assertEqual(len(app.query("Markdown")), 32)
                await self.send(pilot, "Continue")
                messages = model.await_args.args[0]
                self.assertIn("All earlier decisions.", messages[1]["content"])
                self.assertEqual(messages[2]["content"], "Question 31")
                self.assertEqual(app.conversation.count, 33)

    async def test_multiline_history_and_command_menu(self):
        app = self.app
        async with app.run_test(size=(54, 16)) as pilot:
            await pilot.press("/", "d", "i", "tab")
            self.assertEqual(app.editor.text, "/diff ")
            await pilot.press("enter", "up")
            self.assertEqual(app.editor.text, "/diff")
            await pilot.press("escape", "a", "ctrl+j", "b")
            self.assertEqual(app.editor.text, "a\nb")
            await pilot.press("escape", "/", "down", "tab")
            self.assertEqual(app.editor.text, "/session ")
            await pilot.press("escape")
            await self.send(pilot, "/help")
            await pilot.press("pageup")
            await pilot.pause()
            self.assertLess(app.chat.scroll_y, app.chat.max_scroll_y)
            await pilot.press("ctrl+end")
            await pilot.pause()
            self.assertEqual(app.chat.scroll_y, app.chat.max_scroll_y)

    async def test_cancel_discards_preview_and_preserves_next_prompt(self):
        app = self.app
        ready = asyncio.Event()

        async def streaming_model(*args):
            await app.delta("Unverified text")
            ready.set()
            await asyncio.Event().wait()

        with patch("harness2.tui.ChatModel", return_value=streaming_model):
            async with app.run_test() as pilot:
                await pilot.press("a", "enter")
                await asyncio.wait_for(ready.wait(), 2)
                self.assertIsNotNone(app.preview)
                await pilot.press("b", "enter", "escape")
                await pilot.pause()
                self.assertIsNone(app.job)
                self.assertIsNone(app.preview)
                self.assertFalse(app.history)
                self.assertEqual(app.editor.text, "b")
                self.assertEqual(self.store.chats("app"), [])

    async def test_failed_switch_keeps_current_session(self):
        app = self.app
        async with app.run_test() as pilot:
            await self.send(pilot, "/new missing")
            self.assertTrue(app.query(".error"))
            self.assertEqual(app.snapshot["session_id"], "first")
            self.assertEqual((await app.tools.snapshot())["session_id"], "first")

    async def test_offline_demo_leaves_current_project_alone(self):
        app = self.app
        app.model_id = None
        app.args.base_url = None
        async with app.run_test() as pilot:
            await self.send(pilot, "/demo")
            self.assertTrue(app.query(".success"))
            self.assertEqual(self.store.versions("app"), [])
            self.assertEqual(app.snapshot["spec"], baseline())

    async def test_approve_undo_fork_and_freeze(self):
        app = self.app
        app.args.write = True
        app.args.ask = True
        model = AsyncMock(
            side_effect=[
                _tool("create_file", path="ok.txt", content="done"),
                {"content": "done"},
            ]
        )
        with patch("harness2.tui.ChatModel", return_value=model):
            async with app.run_test() as pilot:
                await self.send(pilot, "/new --session editing")
                app.enter_text("write a file")
                await pilot.press("enter")
                async with asyncio.timeout(5):
                    while not app.approval:
                        await pilot.pause(0.02)
                await self.send(pilot, "allow")
                self.assertTrue((app.workspace / "ok.txt").is_file())
                await self.send(pilot, "/changes")
                await self.send(pilot, "/undo")
                self.assertFalse((app.workspace / "ok.txt").exists())
                await self.send(pilot, "/rename Exploration")
                self.assertEqual(self.store.chats("app")[0]["title"], "Exploration")
                await self.send(pilot, "/fork branch")
                self.assertEqual(app.snapshot["session_id"], "branch")
                self.assertEqual(app.conversation.count, 1)
                await self.send(pilot, "/harness freeze locked")
                self.assertTrue(app.snapshot["frozen"])
                self.assertEqual(app.conversation.count, 1)
                self.assertFalse(self.store.show("editing")["frozen"])

    async def test_followup_queue_and_retry(self):
        app = self.app
        ready = asyncio.Event()
        release = asyncio.Event()

        async def respond(*args):
            ready.set()
            await release.wait()
            return {"content": "OK"}

        with patch("harness2.tui.ChatModel", return_value=respond):
            async with app.run_test() as pilot:
                app.enter_text("one")
                await pilot.press("enter")
                await asyncio.wait_for(ready.wait(), timeout=3)
                app.enter_text("/queue two")
                await pilot.press("enter")
                self.assertEqual(app.queue, ["two"])
                release.set()
                async with asyncio.timeout(5):
                    while app.job:
                        await pilot.pause(0.02)
                self.assertEqual(app.conversation.count, 2)
                await self.send(pilot, "/retry")
                self.assertEqual(
                    [t["prompt"] for t in app.conversation.turns], ["one", "two", "two"]
                )

    async def test_model_picker_chooses_model_then_thinking_level(self):
        app = self.app
        with patch(
            "harness2.tui.list_models",
            new=AsyncMock(return_value=["beta", "alpha"]),
        ):
            async with app.run_test() as pilot:
                await self.send(pilot, "/model")
                self.assertEqual(app.selector.kind, "model")
                self.assertEqual(app.choices, ["fixture", "beta", "alpha"])
                await pilot.press("b")
                self.assertEqual(app.choices, ["beta"])
                await pilot.press("enter")
                self.assertEqual(app.selector.kind, "thinking")
                self.assertEqual(app.choices[0], "default")
                await pilot.press("down", "enter")
                await pilot.pause()
                self.assertEqual(app.model_id, "beta")
                self.assertEqual(app.reasoning_effort, "none")
                self.assertEqual(
                    self.store.model_settings(app.snapshot["session_id"]),
                    {"model": "beta", "reasoning_effort": "none"},
                )

    async def test_model_switch_validates_levels_and_allowlist(self):
        app = self.app
        async with app.run_test() as pilot:
            await self.send(pilot, "/model fixture high")
            self.assertEqual(app.reasoning_effort, "high")
            await self.send(pilot, "/model fixture max")
            self.assertTrue(app.query(".error"))
            self.assertEqual(app.model_id, "fixture")
            self.assertEqual(app.reasoning_effort, "high")
            with patch.dict(os.environ, {"H2_ALLOWED_MODELS": "approved"}):
                await self.send(pilot, "/model other")
            self.assertTrue(app.query(".error"))
            self.assertEqual(app.model_id, "fixture")
            await self.send(pilot, "/model fixture")
            self.assertIsNone(app.reasoning_effort)

    async def test_model_settings_survive_fork_and_restart(self):
        app = self.app
        async with app.run_test() as pilot:
            await self.send(pilot, "/model fixture low")
            await self.send(pilot, "/fork branch")
            self.assertEqual(app.snapshot["session_id"], "branch")
            self.assertEqual(app.model_id, "fixture")
            self.assertEqual(app.reasoning_effort, "low")
        app.args.session = None
        app.args.resume = "first"
        restarted = HarnessApp(app.args, self.store)
        async with restarted.run_test():
            self.assertEqual(restarted.model_id, "fixture")
            self.assertEqual(restarted.reasoning_effort, "low")

    async def test_restart_drops_a_saved_level_the_model_no_longer_supports(self):
        app = self.app
        async with app.run_test():
            # "max" exists in the global vocabulary but the chat adapter
            # does not forward it, so a resume must not restore it blindly.
            self.store.set_model_settings(app.snapshot["session_id"], "fixture", "max")
        app.args.session = None
        app.args.resume = "first"
        restarted = HarnessApp(app.args, self.store)
        async with restarted.run_test():
            self.assertEqual(restarted.model_id, "fixture")
            self.assertIsNone(restarted.reasoning_effort)
