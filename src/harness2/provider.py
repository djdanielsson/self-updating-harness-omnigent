"""Direct, non-streaming Chat Completions inference for the Harness² loop."""

import asyncio
import json
import math
from ipaddress import ip_address

import httpx

MAX_RESPONSE_BYTES = 512 * 1024


class ProviderError(RuntimeError):
    """A sanitized error that can be reported by the runner."""


def _loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


class ChatModel:
    """Call a provider with the configured model and optional bearer credential."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str | None = None,
        timeout: float = 90,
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
        if api_key is not None:
            self._headers["Authorization"] = f"Bearer {api_key}"
        self._timeout = timeout
        self.last_usage: dict[str, int] | None = None

    async def __call__(self, messages: list[dict], tools: list[dict]) -> dict:
        self.last_usage = None
        payload = {"model": self._model, "messages": messages, "stream": False}
        if tools:
            payload["tools"] = tools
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
                data = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=16384):
                    data.extend(chunk)
                    if len(data) > MAX_RESPONSE_BYTES:
                        raise ProviderError(
                            "Inference response exceeded the size limit."
                        )
        except (TimeoutError, httpx.TimeoutException):
            raise ProviderError("Inference provider timed out.") from None
        except (httpx.HTTPError, httpx.InvalidURL):
            raise ProviderError("Inference provider request failed.") from None

        try:
            response = json.loads(data)
            choice = response["choices"][0]
            message = choice["message"]
            reason = choice.get("finish_reason")
        except (KeyError, IndexError, TypeError, ValueError, RecursionError):
            raise ProviderError(
                "Inference provider returned an invalid response."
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
        usage = response.get("usage")
        if isinstance(usage, dict):
            counts = {
                field: usage[field]
                for field in ("prompt_tokens", "completion_tokens", "total_tokens")
                if type(usage.get(field)) is int and usage[field] >= 0
            }
            self.last_usage = counts or None
        return message
