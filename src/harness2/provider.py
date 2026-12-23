"""Direct Chat Completions inference for the Harness² loop."""

import asyncio
import json
import math
from collections.abc import AsyncIterator, Awaitable, Callable
from ipaddress import ip_address

import httpx

MAX_RESPONSE_BYTES = 512 * 1024
_INVALID_RESPONSE = "Inference provider returned an invalid response."


class ProviderError(RuntimeError):
    """A sanitized error that can be reported by the runner."""


def _loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


async def _response_chunks(
    response: httpx.Response, chunk_size: int | None = None
) -> AsyncIterator[bytes]:
    size = 0
    async for chunk in response.aiter_bytes(chunk_size=chunk_size):
        size += len(chunk)
        if size > MAX_RESPONSE_BYTES:
            raise ProviderError("Inference response exceeded the size limit.")
        yield chunk


async def _sse_data(response: httpx.Response) -> AsyncIterator[bytes]:
    line = bytearray()
    data = []
    first_line = True
    skip_lf = False
    async for chunk in _response_chunks(response):
        # A CR at the end of a chunk has already ended its line.
        if skip_lf and chunk.startswith(b"\n"):
            chunk = chunk[1:]
        skip_lf = chunk.endswith(b"\r")
        for part in chunk.splitlines(keepends=True):
            line.extend(part.rstrip(b"\r\n"))
            if not part.endswith((b"\r", b"\n")):
                continue
            field_line = bytes(line)
            line.clear()
            if first_line:
                field_line = field_line.removeprefix(b"\xef\xbb\xbf")
                first_line = False
            if not field_line:
                if data:
                    yield b"\n".join(data)
                    data.clear()
                continue
            field, _, value = field_line.partition(b":")
            if field == b"data":
                data.append(value.removeprefix(b" "))


def _append_tool_delta(calls: dict[int, dict[str, list[str]]], delta: dict) -> None:
    index = delta["index"]
    if (
        type(index) is not int
        or index < 0
        or delta.get("type") not in (None, "function")
    ):
        raise ValueError
    call = calls.setdefault(index, {"id": [], "name": [], "arguments": []})
    function = delta.get("function")
    if function is None:
        function = {}
    for name, value in (
        ("id", delta.get("id")),
        ("name", function.get("name")),
        ("arguments", function.get("arguments")),
    ):
        if value is not None:
            if not isinstance(value, str):
                raise TypeError
            call[name].append(value)


async def _stream_completion(
    response: httpx.Response, on_delta: Callable[[str], Awaitable[None]]
) -> tuple[dict, str | None, object]:
    text = []
    calls: dict[int, dict[str, list[str]]] = {}
    reason = usage = None
    seen_choice = done = False
    async for data in _sse_data(response):
        data = data.strip()
        if data == b"[DONE]":
            done = True
            break
        if not data:
            continue
        try:
            frame = json.loads(data.decode("utf-8"))
            if not isinstance(frame, dict) or "error" in frame:
                raise ValueError
            frame_usage = frame.get("usage")
            if frame_usage is not None:
                usage = frame_usage
            choices = frame.get("choices", [] if frame_usage is not None else None)
            if not isinstance(choices, list):
                raise TypeError
            if reason is not None:
                continue
            choice = next(
                (
                    choice
                    for index, choice in enumerate(choices)
                    if choice.get("index", index) == 0
                ),
                None,
            )
            if choice is None:
                continue
            seen_choice = True
            reason = choice.get("finish_reason")
            if reason is not None and not isinstance(reason, str):
                raise TypeError
            delta = choice.get("delta")
            if delta is None and reason is not None:
                continue
            if delta.get("role") not in (None, "assistant"):
                raise ValueError
            if delta.get("refusal"):
                raise ProviderError("Inference provider declined the response.")
            content = delta.get("content")
            if content is not None:
                if not isinstance(content, str):
                    raise TypeError
                content.encode("utf-8")
                text.append(content)
            tool_calls = delta.get("tool_calls")
            if tool_calls is not None:
                if not isinstance(tool_calls, list):
                    raise TypeError
                for tool_delta in tool_calls:
                    _append_tool_delta(calls, tool_delta)
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            raise ProviderError(_INVALID_RESPONSE) from None
        if content:
            await on_delta(content)

    if not seen_choice or (not done and reason is None):
        raise ProviderError(_INVALID_RESPONSE)
    message = {"role": "assistant", "content": "".join(text) if text else None}
    if calls:
        message["tool_calls"] = [
            {
                "id": "".join(parts["id"]),
                "type": "function",
                "function": {
                    "name": "".join(parts["name"]),
                    "arguments": "".join(parts["arguments"]),
                },
            }
            for _, parts in sorted(calls.items())
        ]
    return message, reason, usage


class ChatModel:
    """Call a provider and stream assistant text when an on_delta callback is supplied."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str | None = None,
        timeout: float = 90,
        on_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        try:
            url = httpx.URL(base_url)
        except (httpx.InvalidURL, TypeError):
            raise ValueError("Invalid inference base URL") from None
        if (
            url.scheme not in {"http", "https"}
            or not url.host
            or url.userinfo
            or url.query
            or url.fragment
        ):
            raise ValueError(
                "Inference base URL requires HTTP(S) without credentials, query or fragment"
            )
        if url.scheme == "http" and not _loopback(url.host):
            raise ValueError("Inference base URL requires HTTPS outside loopback")
        if not isinstance(model, str) or not model.strip() or len(model) > 256:
            raise ValueError("Invalid inference model name")
        if api_key is not None and (
            not isinstance(api_key, str)
            or not api_key
            or len(api_key) > 8192
            or not api_key.isascii()
            or not api_key.isprintable()
            or " " in api_key
        ):
            raise ValueError("Invalid inference API key")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Inference timeout must be positive and finite")

        self._url = url.copy_with(
            raw_path=url.raw_path.rstrip(b"/") + b"/chat/completions"
        )
        self._model = model
        self._headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        if on_delta is not None:
            self._headers["Accept"] = "text/event-stream, application/json"
        if api_key is not None:
            self._headers["Authorization"] = f"Bearer {api_key}"
        self._timeout = timeout
        self._on_delta = on_delta
        self.last_usage: dict[str, int] | None = None

    async def __call__(self, messages: list[dict], tools: list[dict]) -> dict:
        self.last_usage = None
        payload = {
            "model": self._model,
            "messages": messages,
            "stream": self._on_delta is not None,
        }
        if tools:
            payload["tools"] = tools
        data = None
        try:
            async with (
                asyncio.timeout(self._timeout),
                httpx.AsyncClient(
                    headers=self._headers,
                    timeout=self._timeout,
                    trust_env=False,
                    follow_redirects=False,
                ) as client,
                client.stream("POST", self._url, json=payload) as response,
            ):
                if not response.is_success:
                    raise ProviderError(
                        f"Inference provider returned HTTP {response.status_code}."
                    )
                media_type = response.headers.get("Content-Type", "").split(";", 1)[0]
                if (
                    self._on_delta is not None
                    and media_type.strip().lower() == "text/event-stream"
                ):
                    message, reason, usage = await _stream_completion(
                        response, self._on_delta
                    )
                else:
                    data = bytearray()
                    async for chunk in _response_chunks(response, chunk_size=16384):
                        data.extend(chunk)
        except (TimeoutError, httpx.TimeoutException):
            raise ProviderError("Inference provider timed out.") from None
        except (httpx.HTTPError, httpx.InvalidURL):
            raise ProviderError("Inference provider request failed.") from None

        if data is not None:
            try:
                completion = json.loads(data)
                choice = completion["choices"][0]
                message = choice["message"]
                reason = choice.get("finish_reason")
                usage = completion.get("usage")
            except (KeyError, IndexError, TypeError, ValueError, RecursionError):
                raise ProviderError(_INVALID_RESPONSE) from None
        if not isinstance(message, dict):
            raise ProviderError(
                "Inference provider returned an invalid assistant message."
            )
        if reason == "length":
            raise ProviderError(
                "Inference response reached the provider's output limit."
            )
        if reason == "content_filter" or message.get("refusal"):
            raise ProviderError("Inference provider declined the response.")
        if reason not in (None, "stop", "tool_calls"):
            raise ProviderError(
                "Inference provider returned an unsupported finish reason."
            )
        if reason == "tool_calls" and not message.get("tool_calls"):
            raise ProviderError(
                "Inference provider returned an empty tool call response."
            )
        if isinstance(usage, dict):
            counts = {
                field: usage[field]
                for field in ("prompt_tokens", "completion_tokens", "total_tokens")
                if type(usage.get(field)) is int and usage[field] >= 0
            }
            self.last_usage = counts or None
        return message
