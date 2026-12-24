"""Chat transcripts, conversation listing and per-session settings.

``ChatStore`` is mixed into the installation store: it uses the store's
transaction helpers but never its publication or version methods. The recovery
journal appends through :func:`append_locked` under the same session lock.
"""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy import delete, insert, literal, select, update
from sqlalchemy.engine import Connection

from .engine import digest, validate_spec
from .provider_protocols import REASONING_EFFORTS
from .schema import (
    Conflict,
    NotFound,
    chat_turns,
    chats,
    draft_events,
    grant,
    label,
    learning_state,
    lock_chat,
    session_record,
    session_settings,
    sessions,
    snapshot,
)


def append_locked(
    connection: Connection, session_id: str, prompt: str, answer: str
) -> int:
    """Append a turn under the same session lock as the recovery journal."""
    chat = chats.c.session_id == session_id
    count = connection.scalar(select(chats.c.turn_count).where(chat))
    updated_at_ns = time.time_ns()
    if count is None:
        seq = 1
        connection.execute(
            insert(chats).values(
                session_id=session_id,
                turn_count=seq,
                summary="",
                through_seq=0,
                title=" ".join(prompt.split())[:80].rstrip(),
                updated_at_ns=updated_at_ns,
            )
        )
    else:
        seq = count + 1
        connection.execute(
            update(chats)
            .where(chat)
            .values(turn_count=seq, updated_at_ns=updated_at_ns)
        )
    connection.execute(
        insert(chat_turns).values(
            session_id=session_id, seq=seq, prompt=prompt, answer=answer
        )
    )
    return seq


def _chat_cutoff(chat, through: int) -> dict:
    changes = {"turn_count": through, "updated_at_ns": time.time_ns()}
    if chat["through_seq"] > through:
        changes.update(summary="", through_seq=0)
    return changes


def truncate_locked(
    connection: Connection, session_id: str, through: int, expected_count: int | None
) -> None:
    """Remove later transcript turns under the caller's session lock."""
    chat_row = chats.c.session_id == session_id
    chat = connection.execute(select(chats).where(chat_row)).mappings().first()
    count = chat["turn_count"] if chat is not None else 0
    if expected_count is not None and count != expected_count:
        raise Conflict("conversation changed before rewind; review it again")
    if through > count:
        raise ValueError("rewind requires a completed conversation turn")
    connection.execute(
        delete(chat_turns).where(
            chat_turns.c.session_id == session_id, chat_turns.c.seq > through
        )
    )
    if through == 0:
        connection.execute(delete(chats).where(chat_row))
    elif through < count:
        connection.execute(
            update(chats).where(chat_row).values(_chat_cutoff(chat, through))
        )


class ChatStore:
    """Transcript and settings operations for one installation database."""

    def fork_chat(
        self,
        session_id: str,
        new_id: str,
        *,
        frozen: bool = False,
        through: int | None = None,
    ) -> dict[str, Any]:
        """Copy a standalone chat and its draft, optionally through a saved turn."""
        with self._write() as connection:
            return self._fork_chat_locked(
                connection, session_id, new_id, frozen=frozen, through=through
            )

    def _fork_chat_locked(
        self,
        connection: Connection,
        session_id: str,
        new_id: str,
        *,
        frozen: bool,
        through: int | None,
    ) -> dict[str, Any]:
        new_id = label(new_id, "session ID")
        if type(frozen) is not bool:
            raise ValueError("frozen must be a boolean")
        if through is not None and (
            type(through) is not int or not 1 <= through < 2**63
        ):
            raise ValueError("fork requires a completed conversation turn")
        source = session_record(connection, session_id, lock=True)
        checks = set(source["allowed_checks"])
        for spec in (source["base_spec"], source["spec"], source["previous_spec"]):
            if spec is not None:
                validate_spec(spec, checks)
        if digest(source["spec"]) != source["digest"]:
            raise ValueError("session draft digest mismatch")
        token, capability = grant()
        row = {column.name: source[column.name] for column in sessions.columns}
        row.update(
            session_id=new_id,
            frozen=frozen or source["frozen"],
            runner_generation=1,
            **capability,
        )
        state = learning_state(source)
        self._create_session(connection, row, state)
        chat = (
            connection.execute(select(chats).where(chats.c.session_id == session_id))
            .mappings()
            .first()
        )
        if through is not None and (chat is None or through > chat["turn_count"]):
            raise ValueError("fork requires a completed conversation turn")
        if chat is not None:
            cutoff = chat["turn_count"] if through is None else through
            connection.execute(
                insert(chats).values(
                    dict(chat) | _chat_cutoff(chat, cutoff) | {"session_id": new_id}
                )
            )
            connection.execute(
                insert(chat_turns).from_select(
                    ["session_id", "seq", "prompt", "answer"],
                    select(
                        literal(new_id),
                        chat_turns.c.seq,
                        chat_turns.c.prompt,
                        chat_turns.c.answer,
                    ).where(
                        chat_turns.c.session_id == session_id,
                        chat_turns.c.seq <= cutoff,
                    ),
                )
            )
        settings = (
            connection.execute(
                select(session_settings).where(
                    session_settings.c.session_id == session_id
                )
            )
            .mappings()
            .first()
        )
        if settings is not None:
            connection.execute(
                insert(session_settings).values(
                    dict(settings)
                    | {"session_id": new_id, "updated_at_ns": time.time_ns()}
                )
            )
        connection.execute(
            insert(draft_events).from_select(
                [
                    "session_id",
                    "sequence",
                    "kind",
                    "previous_digest",
                    "digest",
                    "scopes",
                    "changed_at",
                ],
                select(literal(new_id), *list(draft_events.columns)[1:]).where(
                    draft_events.c.session_id == session_id
                ),
            )
        )
        return {**snapshot(row | state), "token": token}

    def chat(
        self, session_id: str, *, before: int | None = None, limit: int = 30
    ) -> dict[str, Any]:
        """Read a page of retained turns and the session's current summary."""
        session_id = label(session_id, "session ID")
        if type(limit) is not int or not 0 <= limit < 2**63:
            raise ValueError("chat limit must be a nonnegative integer")
        if before is not None and (
            type(before) is not int or not -(2**63) <= before < 2**63
        ):
            raise ValueError("chat cursor must be an integer")
        turns = select(chat_turns).where(chat_turns.c.session_id == session_id)
        if before is not None:
            turns = turns.where(chat_turns.c.seq < before)
        page = turns.order_by(chat_turns.c.seq.desc()).limit(limit).subquery()
        # One statement keeps the page and metadata consistent during a concurrent write.
        query = (
            select(
                chats.c.turn_count,
                chats.c.summary,
                chats.c.through_seq,
                page.c.seq,
                page.c.prompt,
                page.c.answer,
            )
            .select_from(
                sessions.outerjoin(chats).outerjoin(
                    page, chats.c.session_id == page.c.session_id
                )
            )
            .where(sessions.c.session_id == session_id)
            .order_by(page.c.seq)
        )
        with self._engine.connect() as connection:
            rows = connection.execute(query).mappings().all()
        if not rows:
            raise NotFound("session does not exist")
        chat = rows[0]
        return {
            "turns": [
                {"seq": row["seq"], "prompt": row["prompt"], "answer": row["answer"]}
                for row in rows
                if row["seq"] is not None
            ],
            "count": chat["turn_count"] or 0,
            "summary": chat["summary"] or "",
            "through": chat["through_seq"] or 0,
        }

    def append_turn(
        self, session_id: str, generation: int, prompt: str, answer: str
    ) -> None:
        if not isinstance(prompt, str) or not isinstance(answer, str):
            raise ValueError("chat prompt and answer must be text")  # noqa: TRY004
        with self._write() as connection:
            lock_chat(connection, session_id, generation)
            append_locked(connection, session_id, prompt, answer)

    def compact_chat(
        self, session_id: str, generation: int, through: int, summary: str
    ) -> None:
        """Record a summary through a turn, retaining the complete transcript."""
        if type(through) is not int or not 1 <= through < 2**63:
            raise ValueError("chat summary must cover a positive turn number")
        if not isinstance(summary, str):
            raise ValueError("chat summary must be text")  # noqa: TRY004
        with self._write() as connection:
            lock_chat(connection, session_id, generation)
            applied = connection.execute(
                update(chats)
                .where(
                    chats.c.session_id == session_id,
                    chats.c.through_seq <= through,
                    chats.c.turn_count >= through,
                )
                .values(
                    through_seq=through, summary=summary, updated_at_ns=time.time_ns()
                )
            )
            if applied.rowcount != 1:
                raise Conflict("chat changed before compaction")

    def rename_chat(self, session_id: str, generation: int, title: str) -> None:
        """Set the displayed title for a still-active standalone chat."""
        if (
            not isinstance(title, str)
            or not title.strip()
            or not title.isprintable()
            or len(title.strip()) > 80
        ):
            raise ValueError("chat title must be 1 to 80 printable characters")
        with self._write() as connection:
            lock_chat(connection, session_id, generation)
            changed = connection.execute(
                update(chats)
                .where(chats.c.session_id == session_id)
                .values(title=title.strip(), updated_at_ns=time.time_ns())
            )
            if changed.rowcount != 1:
                raise NotFound("chat has no saved turns")

    def clear_chat(self, session_id: str, generation: int) -> None:
        with self._write() as connection:
            lock_chat(connection, session_id, generation)
            connection.execute(
                delete(chat_turns).where(chat_turns.c.session_id == session_id)
            )
            connection.execute(delete(chats).where(chats.c.session_id == session_id))

    def model_settings(self, session_id: str) -> dict[str, Any] | None:
        """Read the model and thinking level last selected for a session."""
        session_id = label(session_id, "session ID")
        with self._engine.connect() as connection:
            row = (
                connection.execute(
                    select(session_settings).where(
                        session_settings.c.session_id == session_id
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            return None
        return {"model": row["model"], "reasoning_effort": row["reasoning_effort"]}

    def set_model_settings(
        self, session_id: str, model: str, reasoning_effort: str | None = None
    ) -> None:
        """Remember the model and thinking level for future turns and resumes."""
        session_id = label(session_id, "session ID")
        if (
            not isinstance(model, str)
            or not model.strip()
            or len(model) > 256
            or not model.isprintable()
        ):
            raise ValueError("invalid model ID")
        if reasoning_effort is not None and reasoning_effort not in REASONING_EFFORTS:
            raise ValueError("invalid thinking level")
        values = {
            "session_id": session_id,
            "model": model,
            "reasoning_effort": reasoning_effort,
            "updated_at_ns": time.time_ns(),
        }
        with self._write() as connection:
            session_record(connection, session_id)
            connection.execute(
                self._insert(session_settings)
                .values(values)
                .on_conflict_do_update(
                    index_elements=[session_settings.c.session_id],
                    set_={
                        key: value
                        for key, value in values.items()
                        if key != "session_id"
                    },
                )
            )

    def chats(self, project: str) -> list[dict[str, Any]]:
        """List sessions in a project that have standalone chat activity."""
        project = label(project, "project")
        query = (
            select(
                sessions.c.session_id,
                sessions.c.version,
                sessions.c.mode,
                sessions.c.frozen,
                chats.c.turn_count.label("count"),
                chats.c.through_seq.label("through"),
                chats.c.title,
                chats.c.updated_at_ns,
            )
            .select_from(sessions.join(chats))
            .where(sessions.c.project == project)
            .order_by(chats.c.updated_at_ns.desc(), sessions.c.session_id)
        )
        with self._engine.connect() as connection:
            results = [dict(row) for row in connection.execute(query).mappings()]
        for chat in results:
            chat["updated_at"] = chat.pop("updated_at_ns") // 1_000_000_000
        return results
