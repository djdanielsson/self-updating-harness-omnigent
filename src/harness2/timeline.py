"""Branch and rewind standalone conversations and their file-tool checkpoints."""

import asyncio
import json
from contextlib import contextmanager
from uuid import uuid4

from sqlalchemy import delete, insert, select, update

from .chat import truncate_locked
from .journal import Journal, _runs
from .schema import lock_chat
from .store import Store
from .workspace import _WRITES, WorkspaceTools


@contextmanager
def workspace_write_guard(store: Store, grant: dict):
    """Keep a workspace file transaction on its current runner generation."""
    with store.write() as db:
        lock_chat(db, grant["session_id"], grant["runner_generation"])
        yield


def fork_session(
    store: Store,
    journal: Journal,
    new_id: str,
    *,
    through: int | None = None,
    frozen: bool = False,
) -> dict:
    """Copy completed turns and their model-visible tool context into a new session."""
    with store.write() as db:
        lock_chat(db, journal.sid, journal.generation)
        grant = store._fork_chat_locked(
            db, journal.sid, new_id, frozen=frozen, through=through
        )
        query = select(_runs.c.seq, _runs.c.started, _runs.c.data).where(
            journal.row, _runs.c.data["status"].as_string() == "completed"
        )
        if through is not None:
            query = query.where(_runs.c.seq <= through)
        copies = [
            {
                "id": uuid4().hex,
                "session_id": new_id,
                "started": started,
                "seq": seq,
                "data": data | {"inherited": True, "failures": {}, "pending_hooks": []},
            }
            for seq, started, data in db.execute(query)
        ]
        if copies:
            db.execute(insert(_runs), copies)
        return grant


def _may_have_edited(data: dict) -> bool:
    if data.get("inherited"):
        return False
    for item in data.get("tools", []):
        name = item["call"]["function"]["name"]
        if name in _WRITES or name == "merge_worker":
            try:
                result = json.loads(item["result"]) if item["result"] else None
            except (TypeError, ValueError):
                return True
            if (
                name == "merge_worker"
                and isinstance(result, dict)
                and "error" in result
                and "merged" not in result
            ):
                continue
            if result != {"error": "Permission denied."}:
                return True
    return False


def _latest(db, journal: Journal):
    return db.execute(
        select(_runs.c.id, _runs.c.data)
        .where(journal.row)
        .order_by(_runs.c.started.desc())
        .limit(1)
    ).first()


def _revise(
    store: Store,
    journal: Journal,
    files: WorkspaceTools,
    through: int | None,
    expected_count: int | None,
) -> int:
    with files.timeline_changes(through) as apply, store.write() as db:
        lock_chat(db, journal.sid, journal.generation)
        latest = _latest(db, journal)
        current_data = latest.data if latest else {}
        failures = current_data.get("failures", {})
        pending = current_data.get("pending_hooks", list(failures))
        if through is None and pending:
            raise ValueError(
                "finish pending verification before clearing the conversation"
            )
        truncate_locked(db, journal.sid, through or 0, expected_count)
        removed = delete(_runs).where(journal.row)
        require_history = False
        affected = (
            journal.row if through is None else journal.row & (_runs.c.seq > through)
        )
        for data in db.scalars(select(_runs.c.data).where(affected)):
            if not _may_have_edited(data):
                continue
            workspace = data.get("workspace")
            if through is None:
                if workspace is not None and workspace != str(files.workspace):
                    raise ValueError(
                        "clear the conversation from its original workspace"
                    )
            else:
                if workspace != str(files.workspace):
                    raise ValueError(
                        "rewind requires checkpoints recorded for this workspace"
                    )
                require_history = True
        removed = removed.where(affected)
        db.execute(removed)
        retained = _latest(db, journal)
        if through is not None:
            if retained:
                data = retained.data | {
                    "failures": failures,
                    "pending_hooks": pending,
                }
                data.pop("context_tokens", None)
                db.execute(
                    update(_runs).where(_runs.c.id == retained.id).values(data=data)
                )
                retained = (retained.id, data)
            elif pending:
                raise ValueError(
                    "finish pending verification before rewinding all turns"
                )
        count = apply(require_history)
    if retained:
        journal.id, journal.data = retained
    else:
        if hasattr(journal, "id"):
            del journal.id
        journal.data = {}
    return count


async def rewind_session(
    store: Store,
    journal: Journal,
    files: WorkspaceTools,
    through: int,
    *,
    expected_count: int,
) -> int:
    """Keep the selected turn and rewind later transcript and file-tool changes."""
    if type(through) is not int or not 0 <= through < 2**63:
        raise ValueError("rewind requires a valid conversation turn")
    return await asyncio.to_thread(
        _revise, store, journal, files, through, expected_count
    )


async def clear_session(store: Store, journal: Journal, files: WorkspaceTools) -> None:
    """Clear history and retain file changes as ordinary undo checkpoints."""
    await asyncio.to_thread(_revise, store, journal, files, None, None)
