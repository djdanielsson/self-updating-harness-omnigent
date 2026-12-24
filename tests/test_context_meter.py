"""Context estimates, provider usage and the terminal meter lifecycle."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from harness2.cli import make_parser
from harness2.runtime import MAX_CONTEXT_BYTES
from harness2.store import Store
from harness2.terminal_ui import HARNESS_THEME, ContextUsage
from harness2.tui import HarnessApp


class ContextMeterTests(unittest.TestCase):
    def test_reports_model_window_and_threshold_colors(self):
        for tokens, color in (
            (1600, HARNESS_THEME.primary),
            (6000, HARNESS_THEME.warning),
            (7600, HARNESS_THEME.error),
        ):
            with self.subTest(tokens=tokens):
                meter = ContextUsage(8000, tokens, 300, 0.002).meter(56, HARNESS_THEME)
                self.assertIn(f"{tokens:,}/8,000 ({tokens // 80}%)", meter.plain)
                self.assertIn("$0.0020 task", meter.plain)
                self.assertIn("▰", meter.plain)
                self.assertIn("▱", meter.plain)
                self.assertEqual(meter.spans[0].style, color)

    def test_reports_payload_estimate_when_the_model_window_is_unknown(self):
        usage = ContextUsage(None, 1600, MAX_CONTEXT_BYTES // 4)
        meter = usage.meter(20, HARNESS_THEME)
        self.assertIn("Payload ~25%", meter.plain)
        self.assertIn("▰", meter.plain)
        self.assertIn("▱", meter.plain)
        self.assertLessEqual(meter.cell_len, 20)
        self.assertIn("Input tokens  1,600", usage.detail()[0])
        self.assertIn("unspecified", usage.detail()[1])
        self.assertIn("65,536/262,144 bytes", usage.detail()[2])


class ContextFooterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        workspace = root / "workspace"
        workspace.mkdir()
        url = f"sqlite:///{root / 'state.db'}"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "H2_DATABASE_URL": url,
                    "H2_CONTEXT_WINDOW": "8000",
                    "XDG_CONFIG_HOME": str(root / "config"),
                },
            )
        )
        store = Store(url)
        self.addCleanup(store.close)
        args = make_parser().parse_args(
            [
                "tui",
                "--session",
                "one",
                "--workspace",
                str(workspace),
                "--base-url",
                "https://model.invalid/v1",
                "--model",
                "fixture",
            ]
        )
        self.app = HarnessApp(args, store)

    async def test_meter_tracks_streaming_resize_and_conversation_changes(self):
        app = self.app
        streaming = asyncio.Event()
        finish = asyncio.Event()

        async def answer(_messages, _tools):
            await app.delta("x" * 8000)
            streaming.set()
            await finish.wait()
            return {"content": "Done."}

        model = AsyncMock(side_effect=answer)
        model.context_window = 8000
        model.last_usage = {"prompt_tokens": 1600, "cost_usd": 0.002}
        with patch.object(app, "make_model", return_value=model):
            async with app.run_test(size=(100, 24)) as pilot:
                app.enter_text("Run a task")
                await pilot.press("enter")
                async with asyncio.timeout(5):
                    try:
                        await streaming.wait()
                        await pilot.pause(0.2)
                        meter = app.query_one("#usage")
                        preview = str(meter.render())
                    finally:
                        finish.set()
                    while app.job:
                        await pilot.pause(0.02)
                self.assertIn("~2,0", preview)
                self.assertIn("▰", preview)
                self.assertIn("1,600/8,000 (20%)", str(meter.render()))
                self.assertIn("$0.0020 task", str(meter.render()))
                await app.command("/context", "")
                await pilot.pause()
                self.assertIn(
                    "20% used · 6,400 free", str(app.chat.children[-1].render())
                )

                self.assertIn(
                    "Latest task  1,600 input", str(app.chat.children[-1].render())
                )
                await pilot.resize_terminal(28, 24)
                await pilot.pause()
                short_meter = str(meter.render())
                self.assertIn("Ctx 20%", short_meter)
                self.assertIn("▰", short_meter)
                self.assertIn("▱", short_meter)
                self.assertLessEqual(meter.render().cell_length, 24)

                await pilot.resize_terminal(100, 24)
                model.side_effect = None
                model.return_value = {"content": "Some compacted history."}
                await app.compact("")
                self.assertNotIn("context_tokens", app.tools.journal.last())
                self.assertIn("~", str(meter.render()))
                self.assertIn("$0.0020 task", str(meter.render()))
                await app.run_prompt("Run a task")
                await app.run_prompt("Run another task")
                with patch.object(app, "approve", new=AsyncMock(return_value=True)):
                    await app.command("/rewind", "2")
                app.refresh_context()
                self.assertEqual(app.conversation.count, 2)
                self.assertIsNone(app.context_usage.reported_tokens)
                self.assertNotIn("context_tokens", app.tools.journal.last())

                await app.run_prompt("Run the last task")
                app.refresh_context()
                self.assertEqual(app.context_usage.reported_tokens, 1600)
                with patch.object(app, "_make_model"):
                    app.apply_model("second")
                    app.apply_model("fixture")
                self.assertIsNone(app.context_usage.reported_tokens)
                self.assertNotIn("context_tokens", app.tools.journal.last())

                await app.command("/clear", "")
                app.refresh_context()
                self.assertEqual(app.context_usage.tokens, 0)
                self.assertIsNone(app.context_usage.cost_usd)
                await pilot.pause()
