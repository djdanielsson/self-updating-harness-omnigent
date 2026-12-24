import json
import os
import time
import unittest
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import AsyncMock, call, patch

import httpx

from harness2.provider import ChatModel, ProviderError, _retry_after, list_models

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "inspect",
            "description": "Inspect the current draft",
            "parameters": {"type": "object", "properties": {}},
        },
    }
]
IMAGE_URL = "data:image/png;base64,AA=="
MESSAGES = [
    {"role": "system", "content": "Follow the rules."},
    {
        "role": "user",
        "content": [
            {"type": "text", "text": "Look"},
            {"type": "image_url", "image_url": {"url": IMAGE_URL}},
        ],
    },
]


class ProvidersTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {}, clear=True))
        self.requests = []
        self.responses = []

        async def handle(request):
            self.requests.append(request)
            response = self.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response

        transport = httpx.MockTransport(handle)
        client = httpx.AsyncClient
        self.client = self.enterContext(
            patch(
                "harness2.provider.httpx.AsyncClient",
                side_effect=lambda **kwargs: client(transport=transport, **kwargs),
            )
        )

    def model(self, **kwargs):
        return ChatModel(base_url="http://127.0.0.1/v1", model="test", **kwargs)

    def event_stream(self, *events):
        self.responses.append(
            httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content="".join(f"data: {json.dumps(event)}\n\n" for event in events),
            )
        )

    async def test_responses_tool_exchange_replays_encrypted_reasoning(self):
        reasoning = {
            "type": "reasoning",
            "id": "rs_1",
            "summary": [],
            "encrypted_content": "opaque",
        }
        self.responses.append(
            httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        reasoning,
                        {
                            "type": "function_call",
                            "call_id": "call_1",
                            "name": "inspect",
                            "arguments": "{}",
                        },
                    ],
                    "usage": {
                        "input_tokens": 12,
                        "output_tokens": 5,
                        "total_tokens": 17,
                    },
                },
            )
        )
        self.event_stream(
            {"type": "response.output_text.delta", "delta": "All "},
            {"type": "response.output_text.delta", "delta": "done"},
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": "All done"}],
                        }
                    ],
                    "usage": {"input_tokens": 20, "output_tokens": 10},
                },
            },
        )
        preview = AsyncMock()
        model = self.model(
            provider="responses",
            api_key="token",
            on_delta=preview,
            reasoning_effort="medium",
            input_cost_per_million=2,
            output_cost_per_million=8,
            context_window=200_000,
        )
        assistant = await model(MESSAGES, TOOLS)
        self.assertEqual(model.last_usage["total_tokens"], 17)
        self.assertEqual(assistant["tool_calls"][0]["id"], "call_1")
        answer = await model(
            [
                *MESSAGES,
                assistant,
                {"role": "tool", "tool_call_id": "call_1", "content": "result"},
            ],
            TOOLS,
        )
        self.assertEqual(answer, {"role": "assistant", "content": "All done"})
        self.assertEqual(preview.await_args_list, [call("All "), call("done")])
        self.assertEqual(model.last_usage["total_tokens"], 30)
        self.assertAlmostEqual(model.last_usage["cost_usd"], 0.00012)
        self.assertEqual(model.context_window, 200_000)
        second = self.requests[1]
        self.assertEqual(second.url.path, "/v1/responses")
        self.assertEqual(second.headers["authorization"], "Bearer token")
        payload = json.loads(second.content)
        self.assertFalse(payload["store"])
        self.assertEqual(payload["reasoning"], {"effort": "medium"})
        self.assertEqual(payload["tools"][0]["name"], "inspect")
        self.assertEqual(
            payload["input"][1]["content"][1],
            {"type": "input_image", "image_url": IMAGE_URL, "detail": "auto"},
        )
        self.assertEqual(payload["input"][2], reasoning)
        self.assertEqual(payload["input"][3]["call_id"], "call_1")
        self.assertEqual(payload["input"][4]["output"], "result")

    async def test_anthropic_streamed_tool_arguments_and_thinking_replay(self):
        self.event_stream(
            {
                "type": "message_start",
                "message": {
                    "type": "message",
                    "usage": {"input_tokens": 15, "cache_read_input_tokens": 5},
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": "", "signature": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "private"},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "opaque"},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {
                    "type": "tool_use",
                    "id": "tool_1",
                    "name": "inspect",
                    "input": {},
                },
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": '{"field":'},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": '"value"}'},
            },
            {"type": "content_block_stop", "index": 1},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 4},
            },
            {"type": "message_stop"},
        )
        self.event_stream(
            {"type": "message_start", "message": {"usage": {"input_tokens": 20}}},
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Done"},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 1},
            },
            {"type": "message_stop"},
        )
        preview = AsyncMock()
        model = self.model(
            provider="anthropic",
            api_key="token",
            on_delta=preview,
            reasoning_effort="low",
        )
        assistant = await model(MESSAGES, TOOLS)
        self.assertEqual(
            json.loads(assistant["tool_calls"][0]["function"]["arguments"]),
            {"field": "value"},
        )
        self.assertEqual(
            model.last_usage,
            {
                "prompt_tokens": 20,
                "completion_tokens": 4,
                "total_tokens": 24,
                "cache_read_input_tokens": 5,
            },
        )
        preview.assert_not_awaited()
        answer = await model(
            [
                *MESSAGES,
                assistant,
                {"role": "tool", "tool_call_id": "tool_1", "content": "result"},
            ],
            TOOLS,
        )
        self.assertEqual(answer["content"], "Done")
        preview.assert_awaited_once_with("Done")
        second = self.requests[1]
        self.assertEqual(second.url.path, "/v1/messages")
        self.assertEqual(second.headers["x-api-key"], "token")
        self.assertNotIn("authorization", second.headers)
        self.assertEqual(second.headers["anthropic-version"], "2023-06-01")
        payload = json.loads(second.content)
        self.assertEqual(payload["system"], "Follow the rules.")
        self.assertEqual(
            payload["thinking"], {"type": "enabled", "budget_tokens": 1024}
        )
        self.assertEqual(
            payload["tools"][0]["input_schema"], TOOLS[0]["function"]["parameters"]
        )
        self.assertEqual(payload["messages"][0]["content"][1]["source"]["data"], "AA==")
        self.assertEqual(payload["messages"][1]["content"][0]["signature"], "opaque")
        self.assertEqual(payload["messages"][2]["content"][0]["tool_use_id"], "tool_1")

    async def test_ollama_environment_and_custom_headers(self):
        self.responses.append(
            httpx.Response(
                200,
                json={
                    "choices": [{"message": {"role": "assistant", "content": "Done"}}]
                },
            )
        )
        with patch.dict(
            "os.environ",
            {
                "H2_PROVIDER": "ollama",
                "H2_HEADERS": '{"X-Runner-Key": "private"}',
                "H2_CONTEXT_WINDOW": "4096",
            },
        ):
            model = ChatModel(
                base_url="http://127.0.0.1:11434", model="llama", max_output_tokens=1024
            )
        await model(MESSAGES, TOOLS)
        request = self.requests[0]
        self.assertEqual(model.context_window, 4096)
        self.assertEqual(request.url.path, "/v1/chat/completions")
        self.assertEqual(request.headers["X-Runner-Key"], "private")
        payload = json.loads(request.content)
        self.assertEqual(payload["messages"], MESSAGES)
        self.assertEqual(payload["tools"], TOOLS)
        self.assertEqual(payload["max_tokens"], 1024)

    async def test_pacing_applies_between_requests(self):
        for _ in range(2):
            self.responses.append(
                httpx.Response(
                    200,
                    json={
                        "choices": [
                            {"message": {"role": "assistant", "content": "Done"}}
                        ]
                    },
                )
            )
        model = self.model(requests_per_minute=60)
        with patch("harness2.provider.asyncio.sleep", new_callable=AsyncMock) as sleep:
            await model([], [])
            await model([], [])
        self.assertEqual(sleep.await_count, 1)
        self.assertGreater(sleep.await_args.args[0], 0)

    async def test_transient_failures_retry_with_bounded_backoff(self):
        self.responses.extend(
            [
                httpx.ConnectError("private details"),
                httpx.Response(
                    429, headers={"Retry-After": "3"}, content=b"private body"
                ),
                httpx.Response(503, content=b"private body"),
            ]
        )
        model = self.model(max_retries=2)
        with (
            patch("harness2.provider.asyncio.sleep", new_callable=AsyncMock) as sleep,
            self.assertRaisesRegex(
                ProviderError, "^Inference provider returned HTTP 503\\.$"
            ),
        ):
            await model([], [])
        self.assertEqual(sleep.await_args_list, [call(0.5), call(3)])
        self.assertEqual(len(self.requests), 3)

    @unittest.skipUnless(hasattr(time, "tzset"), "needs a POSIX timezone")
    def test_retry_after_http_date_without_zone_is_utc(self):
        moment = datetime.now(UTC) + timedelta(seconds=60)
        header = format_datetime(moment).replace("+0000", "-0000")
        response = httpx.Response(429, headers={"Retry-After": header})
        with patch.dict(os.environ, {"TZ": "America/Los_Angeles"}):
            time.tzset()
            delay = _retry_after(response)
        time.tzset()
        self.assertAlmostEqual(delay, 60, delta=5)

    async def test_redirect_does_not_forward_credentials(self):
        self.responses.append(
            httpx.Response(307, headers={"Location": "https://other.example/"})
        )
        with self.assertRaisesRegex(ProviderError, "HTTP 307"):
            await self.model(api_key="private")([], [])
        self.assertEqual(len(self.requests), 1)

    async def test_transport_failure_after_a_preview_is_not_retried(self):
        class InterruptedStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
                raise httpx.ReadError("private transport details")

        self.responses.append(
            httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=InterruptedStream(),
            )
        )
        preview = AsyncMock()
        with self.assertRaisesRegex(
            ProviderError, "^Inference provider request failed\\.$"
        ):
            await self.model(on_delta=preview)([], [])
        self.assertEqual(len(self.requests), 1)
        preview.assert_awaited_once_with("partial")

    async def test_invalid_native_response_is_sanitized(self):
        self.event_stream({"type": "error", "message": "private details"})
        with self.assertRaisesRegex(
            ProviderError, "^Inference provider returned an invalid response\\.$"
        ):
            await self.model(provider="responses", on_delta=AsyncMock())([], [])

    async def test_tls_uses_configured_ca_and_ignores_ambient_proxy(self):
        self.responses.append(
            httpx.Response(
                200,
                json={
                    "choices": [{"message": {"role": "assistant", "content": "Done"}}]
                },
            )
        )
        verify = unittest.mock.Mock()
        with patch(
            "harness2.provider.ssl.create_default_context", return_value=verify
        ) as context:
            model = ChatModel(
                base_url="https://gateway.example/v1",
                model="test",
                ca_bundle="/trusted/ca.pem",
            )
        await model([], [])
        context.assert_called_once_with(cafile="/trusted/ca.pem")
        self.assertIs(self.client.call_args.kwargs["verify"], verify)
        self.assertFalse(self.client.call_args.kwargs["trust_env"])

    def test_headers_reject_control_characters_and_transport_overrides(self):
        for invalid in ({"X-Key": "private\r\n"}, {"Host": "other.example"}):
            with (
                self.subTest(invalid=invalid),
                self.assertRaisesRegex(ValueError, "Invalid inference header"),
            ):
                self.model(headers=invalid)

    async def test_list_models_reads_and_sanitizes_the_endpoint_catalog(self):
        self.responses.append(
            httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "zeta"},
                        {"id": "alpha"},
                        {"id": "alpha"},
                        {"id": ""},
                        {"id": "a" * 257},
                        {"missing": "id"},
                        "not-an-object",
                    ]
                },
            )
        )
        models = await list_models(
            "http://127.0.0.1/v1", api_key="token", provider="chat"
        )
        self.assertEqual(models, ["alpha", "zeta"])
        request = self.requests[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.path, "/v1/models")
        self.assertEqual(request.headers["authorization"], "Bearer token")
        self.assertEqual(request.headers["accept-encoding"], "identity")

    async def test_list_models_uses_anthropic_headers_and_path(self):
        self.responses.append(httpx.Response(200, json={"data": [{"id": "claude"}]}))
        models = await list_models(
            "https://gateway.example", api_key="token", provider="anthropic"
        )
        self.assertEqual(models, ["claude"])
        request = self.requests[0]
        self.assertEqual(request.url.path, "/v1/models")
        self.assertEqual(request.headers["x-api-key"], "token")
        self.assertNotIn("authorization", request.headers)
        self.assertEqual(request.headers["anthropic-version"], "2023-06-01")

    async def test_list_models_failures_are_sanitized(self):
        self.responses.append(httpx.Response(500, content=b"private body"))
        with self.assertRaisesRegex(
            ProviderError, "^Inference provider returned HTTP 500\\.$"
        ):
            await list_models("http://127.0.0.1/v1")
        self.responses.append(httpx.Response(200, json={"models": []}))
        with self.assertRaisesRegex(
            ProviderError, "^Inference provider returned an invalid response\\.$"
        ):
            await list_models("http://127.0.0.1/v1")

    async def test_exhausted_503_is_eligible_for_backup_but_denial_is_not(self):
        from harness2.routes import Fallback

        self.responses.extend([httpx.Response(503), httpx.Response(403)])
        fallback = AsyncMock(return_value={"content": "ok"})
        notices = []
        for status in (503, 403):
            route = Fallback(
                self.model(max_retries=0), fallback, lambda: notices.append("switch")
            )
            if status == 503:
                self.assertEqual(await route([], []), {"content": "ok"})
            else:
                with self.assertRaises(ProviderError):
                    await route([], [])
        fallback.assert_awaited_once()
        self.assertEqual(notices, ["switch"])
