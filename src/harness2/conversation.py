"""Durable standalone conversation and the bounded context shared by CLI and TUI."""

import json
import os

from .compression import summarize
from .runtime import MAX_CONTEXT_BYTES, MAX_CONTEXT_MESSAGES
from .store import Store

PAGE_SIZE = MAX_CONTEXT_MESSAGES // 2


def configured_context_window() -> int | None:
    try:
        window = int(os.getenv("H2_CONTEXT_WINDOW", "0"))
    except ValueError:
        return None
    return window if 1 <= window <= 1_000_000_000 else None


def conversation_bytes(messages: list[dict], summary: str) -> int:
    """Approximate request bytes from the conversation material we can see."""
    if summary:
        messages = [{"role": "assistant", "content": summary}, *messages]
    return len(json.dumps(messages, separators=(",", ":"))) if messages else 0


class Conversation:
    """Keep raw scrollback separate from the portion used for future inference."""

    def __init__(self, store: Store, grant: dict):
        self.store = store
        self.session_id = grant["session_id"]
        self.generation = grant["runner_generation"]
        self.reload()

    def reload(self) -> None:
        chat = self.store.chat(self.session_id, limit=PAGE_SIZE)
        self.turns = chat["turns"]
        self.summary = chat["summary"]
        self.through = chat["through"]
        self.count = chat["count"]

    @property
    def history(self) -> list[dict]:
        messages = []
        for turn in self.turns:
            if turn["seq"] > self.through:
                messages.extend(
                    [
                        {"role": "user", "content": turn["prompt"]},
                        {"role": "assistant", "content": turn["answer"]},
                    ]
                )
        return messages

    def append(self, prompt: str, answer: str) -> None:
        self.store.append_turn(self.session_id, self.generation, prompt, answer)
        self.reload()

    def clear(self) -> None:
        self.store.clear_chat(self.session_id, self.generation)
        self.reload()

    def needs_compaction(self, spec: dict, journal=None, model=None) -> bool:
        """Leave room for the upcoming prompt and tools under the runtime limits."""
        remaining = self.count - self.through
        if remaining < 2:
            return False
        limit = spec.get("policy", {}).get("context_messages", 32)
        window = getattr(model, "context_window", None)
        size = MAX_CONTEXT_BYTES
        if type(window) is int and window > 0:
            size = min(size, window * 3)
        history = journal.context(self.turns, self.through) if journal else self.history
        return (
            remaining * 2 >= limit
            or len(history) >= limit
            or len(json.dumps(history)) >= size // 2
        )

    async def compact(self, model, focus: str = "") -> None:
        # Retain the last complete exchange verbatim when there is older material.
        if self.count == self.through:
            raise ValueError("No new conversation to compress.")
        end = max(self.through + 1, self.count - 1)
        summary = self.summary
        # Page forward, even if older turns no longer fit the runtime history window.
        # Keep partial results private until every page succeeds.
        for start in range(self.through + 1, end + 1, PAGE_SIZE):
            stop = min(start + PAGE_SIZE, end + 1)
            page = self.store.chat(self.session_id, before=stop, limit=stop - start)
            if [t["seq"] for t in page["turns"]] != list(range(start, stop)):
                raise ValueError(
                    "Conversation changed during compression. Resume it again."
                )
            summary = await summarize(model, summary, page["turns"], focus)
        self.store.compact_chat(self.session_id, self.generation, end, summary)
        self.reload()
