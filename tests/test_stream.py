import asyncio
import json
import unittest
from unittest.mock import AsyncMock, call, patch

import httpx

from harness2.provider import ChatModel, ProviderError


def _event(frame):
    return b"data: " + json.dumps(frame, ensure_ascii=False).encode() + b"\n\n"


def _delta(delta, reason=None):
    return _event({"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]})


class _Stream(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


class StreamTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.requests = []
        self.responses = []

        async def handle(request):
            self.requests.append(request)
            return self.responses.pop(0)

        transport = httpx.MockTransport(handle)
        client = httpx.AsyncClient
        self.enterContext(
            patch(
                "harness2.provider.httpx.AsyncClient",
                side_effect=lambda **kwargs: client(transport=transport, **kwargs),
            )
        )

    def model(self, **kwargs):
        return ChatModel(base_url="http://localhost/v1", model="test", **kwargs)

    def stream(self, *chunks):
        stream = _Stream(*chunks)
        self.responses.append(
            httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream; charset=utf-8"},
                stream=stream,
            )
        )
        return stream

    async def test_stream_text_comments_usage_and_fragmented_events(self):
        body = (
            b"\xef\xbb\xbf: ping\r\n\r\n"
            b"event: message\rdata: {\r"
            b'data: "choices":[{"index":0,"delta":{"role":"assistant"}}]}\r\r'
            + _delta({"content": "Hello "})
            + _delta({"content": "🌎"})
            + _delta({}, "stop")
            + _event(
                {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 7,
                        "completion_tokens": 2,
                        "total_tokens": 9,
                    },
                }
            )
            + b"data: [DONE]\n\n"
        )
        self.stream(*(bytes([byte]) for byte in body))
        preview = AsyncMock()
        model = self.model(on_delta=preview)
        messages = [{"role": "user", "content": "Hello"}]
        self.assertEqual(
            await model(messages, []), {"role": "assistant", "content": "Hello 🌎"}
        )
        self.assertEqual(preview.await_args_list, [call("Hello "), call("🌎")])
        self.assertEqual(
            model.last_usage,
            {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9},
        )
        request = self.requests[0]
        self.assertEqual(request.url.path, "/v1/chat/completions")
        self.assertIn("text/event-stream", request.headers["Accept"])
        self.assertEqual(
            json.loads(request.content),
            {"model": "test", "messages": messages, "stream": True},
        )

    async def test_stream_assembles_interleaved_tool_fragments_in_index_order(self):
        self.stream(
            _delta(
                {
                    "tool_calls": [
                        {
                            "index": 1,
                            "id": "call_",
                            "type": "function",
                            "function": {"name": "chec", "arguments": '{"file":'},
                        },
                        {
                            "index": 0,
                            "id": "call_first",
                            "type": "function",
                            "function": {"name": "read", "arguments": "{}"},
                        },
                    ]
                }
            ),
            _delta(
                {
                    "tool_calls": [
                        {
                            "index": 1,
                            "id": "second",
                            "function": {"name": "k", "arguments": '"foo.txt"}'},
                        }
                    ]
                }
            ),
            _delta({}, "tool_calls"),
        )
        preview = AsyncMock()
        message = await self.model(on_delta=preview)([], [{"type": "function"}])
        self.assertEqual(
            message,
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_first",
                        "type": "function",
                        "function": {"name": "read", "arguments": "{}"},
                    },
                    {
                        "id": "call_second",
                        "type": "function",
                        "function": {
                            "name": "check",
                            "arguments": '{"file":"foo.txt"}',
                        },
                    },
                ],
            },
        )
        preview.assert_not_awaited()
        self.assertEqual(
            json.loads(self.requests[0].content)["tools"], [{"type": "function"}]
        )

    async def test_json_fallback_and_default(self):
        message = {"role": "assistant", "content": "Done"}
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                self.responses.append(
                    httpx.Response(200, json={"choices": [{"message": message}]})
                )
                preview = AsyncMock() if streaming else None
                self.assertEqual(await self.model(on_delta=preview)([], []), message)
                self.assertEqual(
                    json.loads(self.requests[-1].content)["stream"], streaming
                )
                if preview is not None:
                    preview.assert_not_awaited()

    async def test_stream_errors_are_sanitized(self):
        for body, error in (
            (_event({"error": {"message": "provider secret"}}), "invalid response"),
            (b"data: provider secret\n\n", "invalid response"),
            (_delta({"content": "partial"}), "invalid response"),
            (_delta({}, "length"), "provider's output limit"),
            (_delta({}, "content_filter"), "declined the response"),
            (_delta({"refusal": "provider secret"}), "declined the response"),
            (_delta({}, "tool_calls"), "empty tool call response"),
            (_delta({}, "unknown"), "unsupported finish reason"),
            (_delta({"tool_calls": [{"index": -1}]}), "invalid response"),
        ):
            with self.subTest(error=error):
                self.stream(body)
                with self.assertRaisesRegex(ProviderError, error) as failure:
                    await self.model(on_delta=AsyncMock())([], [])
                self.assertNotIn("provider secret", str(failure.exception))

    async def test_stream_bounds_an_unterminated_frame(self):
        stream = self.stream(b"data: ", b"a" * 12, b"a" * 32)
        with (
            patch("harness2.provider.MAX_RESPONSE_BYTES", 32),
            self.assertRaisesRegex(ProviderError, "exceeded the size limit"),
        ):
            await self.model(on_delta=AsyncMock())([], [])
        self.assertTrue(stream.closed)

    async def test_cancellation_reaches_the_caller_and_closes_the_response(self):
        entered = asyncio.Event()

        async def preview(text):
            entered.set()
            await asyncio.Future()

        stream = self.stream(_delta({"content": "partial"}), _delta({}, "stop"))
        model = self.model(on_delta=preview)
        task = asyncio.create_task(model([], []))
        self.addCleanup(task.cancel)
        await asyncio.wait_for(entered.wait(), 1)
        self.assertFalse(stream.closed)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(stream.closed)
