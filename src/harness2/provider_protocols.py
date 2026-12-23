"""Translate the runtime's chat messages to native inference protocols."""

import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable

Preview = Callable[[str], Awaitable[None]]
Completion = tuple[dict, str | None, object]

# Shared model vocabulary: the transport and the model policy both use it,
# so it lives below both instead of in either one.
MAX_MODEL_LENGTH = 256
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def valid_model_id(model: object) -> bool:
    """Whether a value is a usable model ID for this runtime."""
    return (
        isinstance(model, str)
        and bool(model.strip())
        and len(model) <= MAX_MODEL_LENGTH
        and model.isprintable()
    )


def _tool_call(call_id: str, name: str, arguments: str) -> dict:
    if not all(isinstance(value, str) for value in (call_id, name, arguments)):
        raise ValueError
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def _assistant(text: list[str], calls: list[dict]) -> dict:
    message = {"role": "assistant", "content": "".join(text) if text else None}
    if calls:
        message["tool_calls"] = calls
    return message


def _stamp(message: dict) -> tuple:
    return (
        message.get("content"),
        tuple(
            (call["id"], call["function"]["name"], call["function"]["arguments"])
            for call in message["tool_calls"]
        ),
    )


def _image(block: dict) -> dict:
    image = block["image_url"]
    if not isinstance(image["url"], str):
        raise TypeError
    return image


def _responses_content(content: str | list[dict]) -> str | list[dict]:
    if isinstance(content, str):
        return content
    result = []
    for block in content:
        if block["type"] == "text":
            result.append({"type": "input_text", "text": block["text"]})
        elif block["type"] == "image_url":
            image = _image(block)
            result.append(
                {
                    "type": "input_image",
                    "image_url": image["url"],
                    "detail": image.get("detail", "auto"),
                }
            )
        else:
            raise ValueError
    return result


def _anthropic_content(content: str | list[dict]) -> list[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    result = []
    for block in content:
        if block["type"] == "text":
            result.append({"type": "text", "text": block["text"]})
        elif block["type"] == "image_url":
            url = _image(block)["url"]
            if url.startswith("data:"):
                metadata, _, data = url[5:].partition(",")
                media_type, _, encoding = metadata.partition(";")
                if (
                    encoding != "base64"
                    or not media_type.startswith("image/")
                    or not data
                ):
                    raise ValueError
                source = {"type": "base64", "media_type": media_type, "data": data}
            else:
                source = {"type": "url", "url": url}
            result.append({"type": "image", "source": source})
        else:
            raise ValueError
    return result


def _anthropic_tool(tool: dict) -> dict:
    function = tool["function"]
    schema = {
        "name": function["name"],
        "input_schema": function.get("parameters", {"type": "object"}),
    }
    if "description" in function:
        schema["description"] = function["description"]
    return schema


def _usage(usage: object) -> dict:
    if not isinstance(usage, dict):
        return {}
    prompt = usage.get("input_tokens")
    cache = {
        name: usage[name]
        for name in ("cache_creation_input_tokens", "cache_read_input_tokens")
        if type(usage.get(name)) is int and usage[name] >= 0
    }
    if type(prompt) is int and prompt >= 0:
        prompt += sum(cache.values())
    return {
        "prompt_tokens": prompt,
        "completion_tokens": usage.get("output_tokens"),
        "total_tokens": usage.get("total_tokens"),
        **cache,
    }


class ResponsesProtocol:
    """Use stateless Responses requests with encrypted reasoning for tool exchanges."""

    def __init__(self, effort: str | None) -> None:
        self._effort = effort
        self._reasoning: dict[tuple, list[dict]] = {}

    def payload(self, messages: list[dict], tools: list[dict]) -> dict:
        items = []
        for message in messages:
            role = message["role"]
            if role == "tool":
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": message["tool_call_id"],
                        "output": message["content"],
                    }
                )
                continue
            if role not in ("system", "developer", "user", "assistant"):
                raise ValueError
            calls = message.get("tool_calls") or []
            if calls:
                items.extend(self._reasoning.get(_stamp(message), []))
            content = message.get("content")
            if content:
                items.append({"role": role, "content": _responses_content(content)})
            for call in calls:
                items.append(
                    {
                        "type": "function_call",
                        "call_id": call["id"],
                        **call["function"],
                    }
                )
        payload = {
            "input": items,
            "store": False,
            "include": ["reasoning.encrypted_content"],
        }
        if tools:
            payload["tools"] = [
                {"type": "function", "strict": False, **tool["function"]}
                for tool in tools
            ]
        if self._effort:
            payload["reasoning"] = {"effort": self._effort}
        return payload

    def completion(self, response: dict) -> Completion:
        status = response["status"]
        if status == "incomplete":
            detail = (response.get("incomplete_details") or {}).get("reason")
            reason = {
                "max_output_tokens": "length",
                "content_filter": "content_filter",
            }.get(detail, "incomplete")
            return _assistant([], []), reason, _usage(response.get("usage"))
        if status != "completed":
            raise ValueError

        text, calls, reasoning = [], [], []
        output = response["output"]
        if not isinstance(output, list):
            raise TypeError
        for item in output:
            item_type = item["type"]
            if item_type == "message":
                for block in item["content"]:
                    if block["type"] == "output_text":
                        text.append(block["text"])
                    elif block["type"] == "refusal":
                        return (
                            _assistant([], []),
                            "content_filter",
                            _usage(response.get("usage")),
                        )
            elif item_type == "function_call":
                calls.append(
                    _tool_call(item["call_id"], item["name"], item["arguments"])
                )
            elif item_type == "reasoning" and item.get("encrypted_content"):
                reasoning.append(item)

        assistant = _assistant(text, calls)
        if calls and reasoning:
            self._reasoning[_stamp(assistant)] = reasoning
            if len(self._reasoning) > 32:
                del self._reasoning[next(iter(self._reasoning))]
        return (
            assistant,
            "tool_calls" if calls else "stop",
            _usage(response.get("usage")),
        )

    async def stream(self, events: AsyncIterator[dict], preview: Preview) -> dict:
        async for event in events:
            kind = event["type"]
            if kind == "response.output_text.delta":
                text = event["delta"]
                text.encode("utf-8")
                if text:
                    await preview(text)
            elif kind in ("response.completed", "response.incomplete"):
                return event["response"]
            elif kind in ("error", "response.failed"):
                raise ValueError
        raise ValueError


class AnthropicProtocol:
    """Use Messages API content blocks with ordered tool results."""

    def __init__(self, model: str, effort: str | None, max_output_tokens: int) -> None:
        version = re.search(
            r"(opus|sonnet|haiku|fable)[-.](\d+)(?:[-.](\d{1,2})(?!\d))?",
            model.lower(),
        )
        family, major, minor = version.groups() if version else ("", "0", "0")
        self._adaptive = int(major) >= 5 or (
            family in ("opus", "sonnet") and (int(major), int(minor or 0)) >= (4, 6)
        )
        if (
            not self._adaptive
            and effort not in (None, "none")
            and max_output_tokens <= 1024
        ):
            raise ValueError(
                "Anthropic manual reasoning requires H2_MAX_OUTPUT_TOKENS above 1024"
            )
        self._effort = "low" if effort == "minimal" else effort
        self._max_output_tokens = max_output_tokens
        self._blocks: dict[tuple, list[dict]] = {}

    def payload(self, messages: list[dict], tools: list[dict]) -> dict:
        items, system = [], []
        for message in messages:
            role = message["role"]
            if role in ("system", "developer"):
                system.append(message["content"])
                continue
            if role == "tool":
                role = "user"
                blocks = [
                    {
                        "type": "tool_result",
                        "tool_use_id": message["tool_call_id"],
                        "content": message["content"],
                    }
                ]
            elif role in ("assistant", "user"):
                calls = message.get("tool_calls") or []
                blocks = self._blocks.get(_stamp(message)) if calls else None
                if blocks is None:
                    content = message.get("content")
                    blocks = _anthropic_content(content) if content else []
                    for call in calls:
                        function = call["function"]
                        arguments = json.loads(function["arguments"])
                        if not isinstance(arguments, dict):
                            raise TypeError
                        blocks.append(
                            {
                                "type": "tool_use",
                                "id": call["id"],
                                "name": function["name"],
                                "input": arguments,
                            }
                        )
            else:
                raise ValueError
            if not blocks:
                continue
            if not items and role == "assistant":
                items.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": "Prior conversation context follows.",
                            }
                        ],
                    }
                )
            if items and items[-1]["role"] == role:
                items[-1]["content"].extend(blocks)
            else:
                items.append({"role": role, "content": list(blocks)})

        payload = {"messages": items, "max_tokens": self._max_output_tokens}
        if system:
            payload["system"] = "\n\n".join(system)
        if tools:
            payload["tools"] = [_anthropic_tool(tool) for tool in tools]
        if self._effort and self._effort != "none":
            self._thinking(payload)
        return payload

    def _thinking(self, payload: dict) -> None:
        if self._adaptive:
            payload["thinking"] = {"type": "adaptive"}
            payload["output_config"] = {"effort": self._effort}
            return
        budget = {
            "low": 1024,
            "medium": 2048,
            "high": 4096,
            "xhigh": 6144,
            "max": 8192,
        }[self._effort]
        payload["thinking"] = {
            "type": "enabled",
            "budget_tokens": min(budget, self._max_output_tokens - 1),
        }

    def completion(self, response: dict) -> Completion:
        text, calls = [], []
        blocks = response["content"]
        if not isinstance(blocks, list):
            raise TypeError
        for block in blocks:
            kind = block["type"]
            if kind == "text":
                text.append(block["text"])
            elif kind == "tool_use":
                if not isinstance(block["input"], dict):
                    raise ValueError
                calls.append(
                    _tool_call(
                        block["id"],
                        block["name"],
                        json.dumps(block["input"], ensure_ascii=False, allow_nan=False),
                    )
                )
            elif kind not in ("thinking", "redacted_thinking"):
                raise ValueError

        reason = {
            "end_turn": "stop",
            "stop_sequence": "stop",
            "tool_use": "tool_calls",
            "max_tokens": "length",
            "model_context_window_exceeded": "length",
            "refusal": "content_filter",
        }.get(response.get("stop_reason"), "unknown")
        assistant = _assistant(text, calls)
        if (
            calls
            and reason == "tool_calls"
            and any(
                part["type"] in ("thinking", "redacted_thinking") for part in blocks
            )
        ):
            self._blocks[_stamp(assistant)] = blocks
            if len(self._blocks) > 32:
                del self._blocks[next(iter(self._blocks))]
        return assistant, reason, _usage(response.get("usage"))

    async def stream(self, events: AsyncIterator[dict], preview: Preview) -> dict:
        message = None
        blocks: list[dict] = []
        active: dict[int, list[str]] = {}
        async for event in events:
            kind = event["type"]
            if kind == "error":
                raise ValueError
            if kind == "ping":
                continue
            if kind == "message_start":
                if message is not None:
                    raise ValueError
                message = event["message"]
                continue
            if message is None:
                raise ValueError
            if kind == "message_delta":
                message.update(event["delta"])
                message["usage"] = {**(message.get("usage") or {}), **event["usage"]}
            elif kind == "message_stop":
                if active:
                    raise ValueError
                message["content"] = blocks
                return message
            elif kind.startswith("content_block_"):
                text = _anthropic_stream_block(event, kind, blocks, active)
                if text:
                    text.encode("utf-8")
                    await preview(text)
        raise ValueError


def _anthropic_stream_block(
    event: dict, kind: str, blocks: list[dict], active: dict[int, list[str]]
) -> str | None:
    index = event["index"]
    if type(index) is not int:
        raise ValueError
    if kind == "content_block_start":
        if index != len(blocks):
            raise ValueError
        block = event["content_block"]
        blocks.append(block)
        active[index] = []
        return block.get("text") if block["type"] == "text" else None

    arguments = active[index]
    block = blocks[index]
    if kind == "content_block_stop":
        del active[index]
        if arguments:
            block["input"] = json.loads("".join(arguments))
        return None
    if kind != "content_block_delta":
        return None

    delta = event["delta"]
    delta_type = delta["type"]
    if delta_type == "input_json_delta" and block["type"] == "tool_use":
        arguments.append(delta["partial_json"])
        return None
    field = {
        ("text", "text_delta"): "text",
        ("thinking", "thinking_delta"): "thinking",
        ("thinking", "signature_delta"): "signature",
    }.get((block["type"], delta_type))
    if field:
        value = delta[field]
        block[field] = block.get(field, "") + value
        if field == "text":
            return value
    return None
