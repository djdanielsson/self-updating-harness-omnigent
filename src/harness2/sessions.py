"""Narrow session interfaces for a single running harness."""

from copy import deepcopy
from threading import RLock
from typing import TYPE_CHECKING

from . import learning
from .engine import apply_patch, baseline, digest, validate_spec

if TYPE_CHECKING:
    from .store import Store


class LocalSession:
    """Let tools work with one runner capability, never with publication methods."""

    def __init__(self, store: "Store", grant: dict):
        self._store = store
        self._token = grant["token"]

    def inspect(self) -> dict:
        return self._store.inspect(self._token)

    def propose(self, patch: dict) -> dict:
        return self._store.propose(self._token, patch)

    def revert(self, expected_digest: str) -> dict:
        return self._store.revert(self._token, expected_digest)


class MemorySession:
    """Process-local clean draft for an Omnigent launch without a controller."""

    def __init__(
        self,
        allowed_checks: list[str],
        frozen: bool = False,
        learning_budget: int | dict[str, int] | None = None,
    ):
        spec = baseline()
        validate_spec(spec, set(allowed_checks))
        self._state = {
            "spec": spec,
            "base_spec": spec,
            "digest": digest(spec),
            "version": "baseline",
            "mode": "clean",
            "allowed_checks": sorted(allowed_checks),
            "frozen": frozen,
            "accepted_patches": 0,
            "draft_sequence": 0,
            "learning_budget": learning.learning_budget(learning_budget),
            "learning_usage": learning.learning_usage(),
        }
        self._previous = None
        self._lock = RLock()

    def inspect(self) -> dict:
        with self._lock:
            return deepcopy(self._state)

    def _replace(self, spec: dict) -> dict:
        self._state.update(
            spec=spec,
            digest=digest(spec),
            draft_sequence=self._state["draft_sequence"] + 1,
        )
        return self.inspect()

    def propose(self, patch: dict) -> dict:
        with self._lock:
            state = self._state
            if state["frozen"]:
                raise ValueError("session is frozen")
            updated = apply_patch(state["spec"], patch, set(state["allowed_checks"]))
            if updated == state["spec"]:
                raise ValueError("proposal leaves the draft unchanged")
            usage, _ = learning.charge(
                state["learning_budget"],
                state["learning_usage"],
                state["spec"],
                updated,
            )
            self._previous = state["spec"]
            state["learning_usage"] = usage
            state["accepted_patches"] = usage["total"]
            return self._replace(updated)

    def revert(self, expected_digest: str) -> dict:
        with self._lock:
            if self._state["frozen"] or self._state["digest"] != expected_digest:
                raise ValueError("session frozen or draft changed before revert")
            if self._previous is None:
                raise ValueError("there is no previous draft to revert to")
            previous, self._previous = self._previous, None
            return self._replace(previous)
