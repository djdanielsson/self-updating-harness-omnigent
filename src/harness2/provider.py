"""Direct inference transports for the Harness² loop."""

import asyncio
import json
import math
import os
import re
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from ipaddress import ip_address

import httpx

from .provider_protocols import AnthropicProtocol, Completion, ResponsesProtocol

MAX_RESPONSE_BYTES = 512 * 1024
_INVALID_RESPONSE = "Inference provider returned an invalid response."
_REQUEST_FAILED = "Inference provider request failed."
_TIMED_OUT = "Inference provider timed out."
_RETRYABLE_STATUSES = {408, 429, 500, 502, 503, 504, 529}
_RETRYABLE_ERRORS = (
    httpx.NetworkError,
    httpx.TimeoutException,
    httpx.RemoteProtocolError,
)
_ENDPOINTS = {
    "chat": b"/chat/completions",
    "responses": b"/responses",
    "anthropic": b"/messages",
    "ollama": b"/chat/completions",
}
# The reasoning vocabulary the runtime understands, in ascending depth. Each
# adapter forwards a subset unchanged; see provider_reasoning_efforts.
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_PROVIDER_EFFORTS = {
    # Chat Completions and Responses fold "max" onto "xhigh".
    "chat": ("none", "minimal", "low", "medium", "high", "xhigh"),
    "responses": ("none", "minimal", "low", "medium", "high", "xhigh"),
    # The Anthropic adapter disables thinking for "none", folds "minimal" onto
    # "low", and budgets the remaining levels.
    "anthropic": ("none", "low", "medium", "high", "xhigh", "max"),
    "ollama": ("none", "minimal", "low", "medium", "high", "xhigh"),
}
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_\x60|~0-9A-Za-z-]+")
_RESERVED_HEADERS = {
    "accept",
    "accept-encoding",
    "connection",
    "content-encoding",
    "content-length",
    "content-type",
    "host",
    "proxy-authorization",
    "transfer-encoding",
    "upgrade",
}


class ProviderError(RuntimeError):
    """A sanitized error that can be reported by the runner."""


class _TransientError(ProviderError):
    def __init__(self, message: str, retry_after: float = 0) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _base_url(base_url: str) -> httpx.URL:
    """Validate an inference API root shared by requests and model listing."""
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
    return url


def _api_path(url: httpx.URL, provider: str) -> bytes:
    base_path = url.raw_path.rstrip(b"/")
    if not base_path and (
        provider in ("anthropic", "ollama") or url.host == "api.openai.com"
    ):
        base_path = b"/v1"
    return base_path


def _api_key(api_key: str | None) -> None:
    if api_key is not None and (
        not isinstance(api_key, str)
        or not api_key
        or len(api_key) > 8192
        or not api_key.isascii()
        or not api_key.isprintable()
        or " " in api_key
    ):
        raise ValueError("Invalid inference API key")


def _verify(ca_bundle: str | None) -> bool | ssl.SSLContext:
    ca_bundle = os.environ.get("H2_CA_BUNDLE") if ca_bundle is None else ca_bundle
    if ca_bundle is None:
        return True
    try:
        return ssl.create_default_context(cafile=ca_bundle)
    except (OSError, TypeError, ValueError):
        raise ValueError("Invalid inference CA bundle") from None


def provider_reasoning_efforts(provider: str | None = None) -> tuple[str, ...]:
    """Return the thinking levels *provider* forwards, in ascending order."""
    provider = os.environ.get("H2_PROVIDER", "chat") if provider is None else provider
    if provider not in _ENDPOINTS:
        raise ValueError("Invalid H2_PROVIDER")
    return _PROVIDER_EFFORTS[provider]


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


def _number(name: str, value, default, conversion, minimum, maximum):
    if value is None:
        configured = os.environ.get(name)
        if configured is None:
            return default
        try:
            value = conversion(configured)
        except (ValueError, OverflowError):
            raise ValueError(f"Invalid {name}") from None
    types = (int,) if conversion is int else (int, float)
    if type(value) not in types or not minimum <= value <= maximum:
        raise ValueError(f"Invalid {name}")
    return value


def _configured_headers(headers: dict[str, str] | None) -> dict[str, str]:
    if headers is None:
        try:
            headers = json.loads(os.environ.get("H2_HEADERS", "{}"))
        except (ValueError, RecursionError):
            raise ValueError("Invalid inference headers") from None
    if not isinstance(headers, dict) or len(headers) > 32:
        raise ValueError("Invalid inference headers")
    normalized = {}
    for name, value in headers.items():
        if (
            not isinstance(name, str)
            or len(name) > 128
            or not _HEADER_NAME.fullmatch(name)
        ):
            raise ValueError("Invalid inference header name")
        name = name.lower()
        if name in _RESERVED_HEADERS or name in normalized:
            raise ValueError("Invalid inference header name")
        if (
            not isinstance(value, str)
            or len(value) > 8192
            or not value.isascii()
            or (value and not value.isprintable())
            or value != value.strip()
        ):
            raise ValueError("Invalid inference header value")
        normalized[name] = value
    return normalized


def _retry_after(response: httpx.Response) -> float:
    value = response.headers.get("Retry-After")
    if not value:
        return 0
    try:
        delay = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            delay = (date.astimezone(UTC) - datetime.now(UTC)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return 0
    return max(delay, 0) if math.isfinite(delay) else 0


async def _events(response: httpx.Response) -> AsyncIterator[dict]:
    async for data in _sse_data(response):
        data = data.strip()
        if data == b"[DONE]":
            return
        if data:
            event = json.loads(data.decode("utf-8"))
            if not isinstance(event, dict):
                raise ValueError
            yield event


def _chat_completion(completion: dict) -> Completion:
    choice = completion["choices"][0]
    return choice["message"], choice.get("finish_reason"), completion.get("usage")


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
        provider: str | None = None,
        context_window: int | None = None,
        reasoning_effort: str | None = None,
        ca_bundle: str | None = None,
        headers: dict[str, str] | None = None,
        max_retries: int | None = None,
        requests_per_minute: float | None = None,
        input_cost_per_million: float | None = None,
        output_cost_per_million: float | None = None,
        max_output_tokens: int | None = None,
    ) -> None:
        url = _base_url(base_url)
        if not isinstance(model, str) or not model.strip() or len(model) > 256:
            raise ValueError("Invalid inference model name")
        _api_key(api_key)
        if type(timeout) not in (float, int) or not 0 < timeout < math.inf:
            raise ValueError("Inference timeout must be positive and finite")

        provider = (
            os.environ.get("H2_PROVIDER", "chat") if provider is None else provider
        )
        if not isinstance(provider, str) or provider not in _ENDPOINTS:
            raise ValueError("Invalid H2_PROVIDER")
        if reasoning_effort is None:
            reasoning_effort = os.environ.get("H2_REASONING_EFFORT")
        if (
            reasoning_effort is not None
            and reasoning_effort not in REASONING_EFFORTS
        ):
            raise ValueError("Invalid H2_REASONING_EFFORT")
        max_output_tokens = _number(
            "H2_MAX_OUTPUT_TOKENS", max_output_tokens, None, int, 1, 1_000_000_000
        )
        self.context_window = _number(
            "H2_CONTEXT_WINDOW", context_window, None, int, 1, 1_000_000_000
        )
        self._max_retries = _number("H2_MAX_RETRIES", max_retries, 2, int, 0, 5)
        rpm = _number(
            "H2_REQUESTS_PER_MINUTE", requests_per_minute, 0, float, 0, 1_000_000
        )
        self._interval = 60 / rpm if rpm else 0
        self._rate_lock = asyncio.Lock()
        self._next_request = 0.0
        self._input_price = _number(
            "H2_INPUT_COST_PER_MILLION",
            input_cost_per_million,
            None,
            float,
            0,
            1_000_000,
        )
        self._output_price = _number(
            "H2_OUTPUT_COST_PER_MILLION",
            output_cost_per_million,
            None,
            float,
            0,
            1_000_000,
        )

        self._headers = _configured_headers(headers)
        self._headers["Accept"] = (
            "text/event-stream, application/json"
            if on_delta is not None
            else "application/json"
        )
        self._headers["Accept-Encoding"] = "identity"
        self._verify = _verify(ca_bundle)

        self._native: ResponsesProtocol | AnthropicProtocol | None = None
        if provider == "responses":
            responses_effort = (
                "xhigh" if reasoning_effort == "max" else reasoning_effort
            )
            self._native = ResponsesProtocol(responses_effort)
        elif provider == "anthropic":
            limit = max_output_tokens or 8192
            self._native = AnthropicProtocol(model, reasoning_effort, limit)
            self._headers.setdefault("anthropic-version", "2023-06-01")
        if api_key is not None:
            key, value = (
                ("x-api-key", api_key)
                if provider == "anthropic"
                else ("authorization", f"Bearer {api_key}")
            )
            self._headers[key] = value

        self._url = url.copy_with(
            raw_path=_api_path(url, provider) + _ENDPOINTS[provider]
        )
        self._provider = provider
        self._model = model
        self._timeout = timeout
        self._on_delta = on_delta
        self._effort = reasoning_effort
        self._max_output = max_output_tokens
        self._stream_usage = (
            os.environ.get(
                "H2_STREAM_USAGE",
                "1" if provider == "ollama" or url.host == "api.openai.com" else "0",
            )
            == "1"
        )
        self.last_usage: dict[str, int | float] | None = None

    def _payload(self, messages: list[dict], tools: list[dict]) -> dict:
        payload = {"model": self._model, "stream": self._on_delta is not None}
        if self._native:
            payload.update(self._native.payload(messages, tools))
            if self._provider == "responses" and self._max_output is not None:
                payload["max_output_tokens"] = self._max_output
            return payload

        payload["messages"] = messages
        if tools:
            payload["tools"] = tools
        if self._effort:
            payload["reasoning_effort"] = (
                "xhigh"
                if self._provider == "chat" and self._effort == "max"
                else self._effort
            )
        if self._max_output is not None:
            name = (
                "max_tokens" if self._provider == "ollama" else "max_completion_tokens"
            )
            payload[name] = self._max_output
        if self._on_delta is not None and self._stream_usage:
            payload["stream_options"] = {"include_usage": True}
        return payload

    async def _pace(self) -> None:
        if not self._interval:
            return
        loop = asyncio.get_running_loop()
        async with self._rate_lock:
            delay = self._next_request - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            self._next_request = loop.time() + self._interval

    async def _request(
        self,
        client: httpx.AsyncClient,
        payload: dict,
        preview: Callable[[str], Awaitable[None]],
    ) -> Completion:
        async with client.stream("POST", self._url, json=payload) as response:
            if not response.is_success:
                error = f"Inference provider returned HTTP {response.status_code}."
                if response.status_code in _RETRYABLE_STATUSES:
                    raise _TransientError(error, _retry_after(response))
                raise ProviderError(error)
            media_type = response.headers.get("Content-Type", "").split(";", 1)[0]
            stream = (
                self._on_delta is not None
                and media_type.strip().lower() == "text/event-stream"
            )
            if stream and self._native is None:
                return await _stream_completion(response, preview)
            try:
                if stream:
                    completion = await self._native.stream(_events(response), preview)
                else:
                    data = bytearray()
                    async for chunk in _response_chunks(response, chunk_size=16384):
                        data.extend(chunk)
                    completion = json.loads(data)
                if self._native:
                    return self._native.completion(completion)
                return _chat_completion(completion)
            except (
                AttributeError,
                IndexError,
                KeyError,
                TypeError,
                ValueError,
                RecursionError,
            ):
                raise ProviderError(_INVALID_RESPONSE) from None

    async def _complete(self, client: httpx.AsyncClient, payload: dict) -> Completion:
        previewed = False

        async def preview(text: str) -> None:
            nonlocal previewed
            previewed = True
            await self._on_delta(text)

        for attempt in range(self._max_retries + 1):
            await self._pace()
            try:
                return await self._request(client, payload, preview)
            except _TransientError as exc:
                error, retry_after = str(exc), exc.retry_after
            except _RETRYABLE_ERRORS as exc:
                error = (
                    _TIMED_OUT
                    if isinstance(exc, httpx.TimeoutException)
                    else _REQUEST_FAILED
                )
                retry_after = 0
            except (httpx.HTTPError, httpx.InvalidURL):
                raise ProviderError(_REQUEST_FAILED) from None

            if previewed or attempt == self._max_retries or retry_after > 10:
                raise ProviderError(error)
            await asyncio.sleep(max(retry_after, 0.5 * 2**attempt))

        raise AssertionError("Inference retries exhausted")

    def _record_usage(self, usage: object) -> None:
        if not isinstance(usage, dict):
            return
        counts = {
            field: usage[field]
            for field in (
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
                "cache_creation_input_tokens",
                "cache_read_input_tokens",
            )
            if type(usage.get(field)) is int and usage[field] >= 0
        }
        prompt = counts.get("prompt_tokens")
        completion = counts.get("completion_tokens")
        if prompt is not None and completion is not None:
            counts.setdefault("total_tokens", prompt + completion)
            if self._input_price is not None and self._output_price is not None:
                # An estimate based on the configured blended rates for this model.
                try:
                    cost = (
                        prompt * self._input_price + completion * self._output_price
                    ) / 1_000_000
                except OverflowError:
                    cost = math.inf
                if math.isfinite(cost):
                    counts["cost_usd"] = cost
        self.last_usage = counts or None

    async def __call__(self, messages: list[dict], tools: list[dict]) -> dict:
        self.last_usage = None
        try:
            payload = self._payload(messages, tools)
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            raise ProviderError(
                "Invalid inference request messages or tools."
            ) from None
        try:
            async with (
                asyncio.timeout(self._timeout),
                httpx.AsyncClient(
                    headers=self._headers,
                    timeout=self._timeout,
                    trust_env=False,
                    follow_redirects=False,
                    verify=self._verify,
                ) as client,
            ):
                message, reason, usage = await self._complete(client, payload)
        except TimeoutError:
            raise ProviderError(_TIMED_OUT) from None
        except (TypeError, ValueError, RecursionError):
            raise ProviderError(
                "Invalid inference request messages or tools."
            ) from None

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
        self._record_usage(usage)
        return message


async def list_models(
    base_url: str,
    *,
    api_key: str | None = None,
    provider: str | None = None,
    timeout: float = 10,
    ca_bundle: str | None = None,
    headers: dict[str, str] | None = None,
) -> list[str]:
    """List the model IDs an inference endpoint advertises.

    Uses the ``GET /models`` route served by OpenAI-compatible, Ollama and
    Anthropic APIs. Raises :class:`ProviderError` when the endpoint cannot be
    read, so callers can fall back to configured model IDs.
    """
    url = _base_url(base_url)
    _api_key(api_key)
    if type(timeout) not in (float, int) or not 0 < timeout < math.inf:
        raise ValueError("Inference timeout must be positive and finite")
    provider = os.environ.get("H2_PROVIDER", "chat") if provider is None else provider
    if provider not in _ENDPOINTS:
        raise ValueError("Invalid H2_PROVIDER")
    request_headers = _configured_headers(headers)
    request_headers["Accept"] = "application/json"
    request_headers["Accept-Encoding"] = "identity"
    if provider == "anthropic":
        request_headers.setdefault("anthropic-version", "2023-06-01")
    if api_key is not None:
        key, value = (
            ("x-api-key", api_key)
            if provider == "anthropic"
            else ("authorization", f"Bearer {api_key}")
        )
        request_headers[key] = value
    target = url.copy_with(raw_path=_api_path(url, provider) + b"/models")
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(
                headers=request_headers,
                timeout=timeout,
                trust_env=False,
                follow_redirects=False,
                verify=_verify(ca_bundle),
            ) as client:
                async with client.stream("GET", target) as response:
                    if not response.is_success:
                        raise ProviderError(
                            f"Inference provider returned HTTP {response.status_code}."
                        )
                    data = bytearray()
                    async for chunk in _response_chunks(response, chunk_size=16384):
                        data.extend(chunk)
    except TimeoutError:
        raise ProviderError(_TIMED_OUT) from None
    except (httpx.HTTPError, httpx.InvalidURL):
        raise ProviderError(_REQUEST_FAILED) from None
    try:
        payload = json.loads(data)
        items = payload["data"]
        if not isinstance(items, list):
            raise TypeError
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ProviderError(_INVALID_RESPONSE) from None
    models = set()
    for item in items:
        model = item.get("id") if isinstance(item, dict) else None
        if (
            isinstance(model, str)
            and model.strip()
            and len(model) <= 256
            and model.isprintable()
        ):
            models.add(model)
    return sorted(models)
