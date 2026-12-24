"""Exercise file completion, activity details, settings and image paste."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from harness2.cli import make_parser
from harness2.demo import _tool
from harness2.store import Store
from harness2.tui import HarnessApp, ToolResult


class TerminalUITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(temporary)
        self.workspace = root / "work"
        self.workspace.mkdir()
        self.config = root / "config" / "harness2"
        self.config.mkdir(parents=True)
        url = f"sqlite:///{root / 'state.db'}"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "H2_DATABASE_URL": url,
                    "H2_CONTEXT_WINDOW": "8000",
                    "XDG_CONFIG_HOME": str(self.config.parent),
                },
            )
        )
        self.store = Store(url)
        self.addCleanup(self.store.close)
        self.args = make_parser().parse_args(
            [
                "tui",
                "--project",
                "test",
                "--session",
                "one",
                "--workspace",
                str(self.workspace),
                "--base-url",
                "https://model.invalid/v1",
                "--model",
                "fixture",
            ]
        )

    async def test_fuzzy_completion_replaces_only_the_reference(self):
        source = self.workspace / "src"
        source.mkdir()
        (source / "request handler.py").write_text("Hi\n")
        (self.workspace / ".env").write_text("excluded\n")
        (self.workspace / "linked.py").symlink_to(source / "request handler.py")
        app = HarnessApp(self.args, self.store)
        async with app.run_test() as pilot:
            app.enter_text("First line\nInspect @rqhd, then report")
            app.editor.move_cursor((1, 13))
            await pilot.pause()
            self.assertEqual(app.choices, ["src/request handler.py"])
            await pilot.press("tab")
            self.assertEqual(
                app.editor.text,
                'First line\nInspect @"src/request handler.py", then report',
            )
            self.assertIn("Hi", await app.tools.files.instructions(app.editor.text))
            app.enter_text("@")
            await pilot.pause()
            self.assertNotIn(".env", app.choices)
            self.assertNotIn("linked.py", app.choices)

    async def test_tool_result_expands_and_status_uses_current_request(self):
        (self.workspace / "example.txt").write_text("one\ntwo\n")
        model = AsyncMock(
            side_effect=[_tool("read_file", path="example.txt"), {"content": "Done"}]
        )
        model.last_usage = {"prompt_tokens": 1600, "cost_usd": 0.002}
        app = HarnessApp(self.args, self.store)
        with patch("harness2.tui.ChatModel", return_value=model):
            async with app.run_test() as pilot:
                app.enter_text("Read the example")
                await pilot.press("enter")
                async with asyncio.timeout(5):
                    while app.job:
                        await pilot.pause(0.02)
                row = app.query_one(ToolResult)
                self.assertTrue(row.collapsed)
                self.assertIn("one\ntwo", str(row.details.render()))
                await pilot.press("ctrl+o")
                self.assertFalse(row.collapsed)
                await pilot.press("ctrl+o")
                self.assertTrue(row.collapsed)
                usage = str(app.query_one("#usage").render())
                self.assertIn("1,600/8,000 (20%)", usage)
                self.assertIn("$0.0040 task", usage)

    async def test_theme_shortcuts_and_clipboard_image(self):
        (self.config / "tui.toml").write_text(
            'theme = "textual-light"\n[shortcuts]\nnewline = "f2"\npaste_image = "f3"\n'
        )
        app = HarnessApp(self.args, self.store)
        image = b"\x89PNG\r\n\x1a\nexample"
        with patch("harness2.tui.clipboard_image", new=AsyncMock(return_value=image)):
            async with app.run_test() as pilot:
                self.assertEqual(app.theme, "textual-light")
                await pilot.press("a", "f2", "b", "f3")
                self.assertEqual(app.editor.text, "a\nb")
                self.assertTrue(
                    app.attachment["image_url"]["url"].startswith(
                        "data:image/png;base64,"
                    )
                )
                self.assertIn("image", str(app.query_one("#pin").render()))
