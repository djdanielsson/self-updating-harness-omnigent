"""Cross-page compression stays durable and never replaces the raw transcript."""

import asyncio
import json
import tempfile
import unittest
from unittest.mock import AsyncMock

from harness2.conversation import PAGE_SIZE, Conversation
from harness2.provider import ProviderError
from harness2.store import Store


class ConversationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(f"sqlite:///{tmp.name}/state.db")
        self.addCleanup(self.store.close)
        self.grant = self.store.new("billing", "test", [])
        self.chat = Conversation(self.store, self.grant)

    def seed(self, n):
        for i in range(n):
            self.store.append_turn("test", 1, f"prompt {i}", f"answer {i}")
        self.chat.reload()

    async def test_all_pages_feed_the_summary_in_order(self):
        self.seed(PAGE_SIZE + 3)
        model = AsyncMock(
            side_effect=[{"content": "Page one"}, {"content": "Both pages"}]
        )
        await self.chat.compact(model)
        pages = [
            json.loads(call.args[0][1]["content"]) for call in model.await_args_list
        ]
        self.assertEqual(
            [t["seq"] for p in pages for t in p["turns"]], list(range(1, PAGE_SIZE + 3))
        )
        self.assertEqual(pages[1]["previous"], "Page one")
        resumed = Conversation(self.store, self.store.refresh("test"))
        self.assertEqual(resumed.summary, "Both pages")
        self.assertEqual(
            resumed.history,
            [
                {"role": "user", "content": f"prompt {PAGE_SIZE + 2}"},
                {"role": "assistant", "content": f"answer {PAGE_SIZE + 2}"},
            ],
        )
        self.assertEqual(
            self.store.chat("test", before=2)["turns"][0]["prompt"], "prompt 0"
        )

    async def test_abort_second_batch_keeps_original_summary(self):
        self.seed(1)
        await self.chat.compact(AsyncMock(return_value={"content": "Initial summary"}))
        self.seed(PAGE_SIZE + 2)
        original = self.store.chat("test", limit=100)
        for error in [asyncio.CancelledError(), ProviderError("model offline")]:
            model = AsyncMock(side_effect=[{"content": "Partial"}, error])
            with self.assertRaises(type(error)):
                await self.chat.compact(model)
            self.assertEqual(self.chat.summary, "Initial summary")
            self.assertEqual(self.store.chat("test", limit=100), original)

    async def test_auto_compaction_honors_window_and_ignores_covered_turns(self):
        self.seed(2)
        spec = {"policy": {"context_messages": 4}}
        self.assertFalse(self.chat.needs_compaction({}))
        self.assertTrue(self.chat.needs_compaction(spec))
        await self.chat.compact(AsyncMock(return_value={"content": "Summary"}))
        self.assertFalse(self.chat.needs_compaction(spec))
        self.chat.append("New prompt", "Next answer")
        self.assertTrue(self.chat.needs_compaction(spec))
