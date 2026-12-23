"""Trusted storage for immutable versions, private drafts, and standalone chats."""

from __future__ import annotations

import hashlib
import re
import secrets
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    delete,
    insert,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection, make_url

from .engine import apply_patch, baseline, digest, validate_spec


class Unauthorized(ValueError):
    """The runner capability is invalid, revoked or expired."""


class Conflict(ValueError):
    """The requested change conflicts with current controller state."""


class NotFound(ValueError):
    """The specified binding or version does not exist."""


_BASELINE = "baseline"
_GRANT_SECONDS = 12 * 60 * 60
_MAX_PATCHES = 2
_MAX_LABEL = 255
_DIGEST_LENGTH = 64
_DIGEST_NAME = re.compile(r"[0-9a-fA-F]{64}")
_Record = Mapping[str, Any]

_metadata = MetaData()

_sessions = Table(
    "h2_sessions",
    _metadata,
    Column("session_id", String(_MAX_LABEL), primary_key=True),
    Column("project", String(_MAX_LABEL), nullable=False),
    Column("mode", String(8), nullable=False),
    Column("version", String(_MAX_LABEL), nullable=False),
    Column("frozen", Boolean, nullable=False),
    Column("allowed_checks", JSON, nullable=False),
    Column("base_spec", JSON, nullable=False),
    Column("spec", JSON, nullable=False),
    Column("digest", String(_DIGEST_LENGTH), nullable=False),
    Column("previous_spec", JSON(none_as_null=True)),
    Column("draft_sequence", Integer, nullable=False),
    Column("accepted_patches", Integer, nullable=False),
    Column("runner_generation", BigInteger, nullable=False),
    Column("token_hash", String(64), unique=True),
    Column("grant_expires_at", BigInteger),
    CheckConstraint("mode IN ('clean', 'project', 'saved')"),
    CheckConstraint(
        "runner_generation >= 1 AND draft_sequence >= 0 AND accepted_patches >= 0"
    ),
    CheckConstraint("(token_hash IS NULL) = (grant_expires_at IS NULL)"),
)

_versions = Table(
    "h2_versions",
    _metadata,
    Column("project", String(_MAX_LABEL), primary_key=True),
    Column("name", String(_MAX_LABEL), primary_key=True),
    Column("digest", String(_DIGEST_LENGTH), nullable=False),
    Column("parent", String(_MAX_LABEL), nullable=False),
    Column("parent_digest", String(_DIGEST_LENGTH), nullable=False),
    Column("spec", JSON, nullable=False),
    Column("source_session", String(_MAX_LABEL), nullable=False),
    Column("saved_at", BigInteger, nullable=False),
)

_heads = Table(
    "h2_heads",
    _metadata,
    Column("project", String(_MAX_LABEL), primary_key=True),
    Column("name", String(_MAX_LABEL), nullable=False),
    Column("generation", BigInteger, nullable=False),
    CheckConstraint("generation >= 0"),
)

_head_events = Table(
    "h2_head_events",
    _metadata,
    Column("project", String(_MAX_LABEL), primary_key=True),
    Column("generation", BigInteger, primary_key=True),
    Column("previous_name", String(_MAX_LABEL), nullable=False),
    Column("name", String(_MAX_LABEL), nullable=False),
    Column("changed_at", BigInteger, nullable=False),
)

_chats = Table(
    "h2_chats",
    _metadata,
    Column(
        "session_id",
        String(_MAX_LABEL),
        ForeignKey(_sessions.c.session_id),
        primary_key=True,
    ),
    Column("turn_count", BigInteger, nullable=False),
    Column("summary", Text, nullable=False),
    Column("through_seq", BigInteger, nullable=False),
    Column("title", String(80), nullable=False),
    Column("updated_at_ns", BigInteger, nullable=False),
    CheckConstraint("turn_count >= 1 AND through_seq BETWEEN 0 AND turn_count"),
)

_chat_turns = Table(
    "h2_chat_turns",
    _metadata,
    Column(
        "session_id",
        String(_MAX_LABEL),
        ForeignKey(_chats.c.session_id),
        primary_key=True,
    ),
    Column("seq", BigInteger, primary_key=True),
    Column("prompt", Text, nullable=False),
    Column("answer", Text, nullable=False),
    CheckConstraint("seq >= 1"),
)


def _label(value: str, description: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > _MAX_LABEL
        or not value.isprintable()
        or value.strip() != value
    ):
        raise ValueError(f"invalid {description}")
    return value


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _grant() -> tuple[str, dict[str, Any]]:
    token = secrets.token_urlsafe(32)
    return token, {
        "token_hash": _token_hash(token),
        "grant_expires_at": int(time.time()) + _GRANT_SECONDS,
    }


def _snapshot(row: _Record) -> dict[str, Any]:
    fields = (
        "session_id",
        "project",
        "mode",
        "version",
        "frozen",
        "allowed_checks",
        "base_spec",
        "spec",
        "digest",
        "draft_sequence",
        "accepted_patches",
        "runner_generation",
        "grant_expires_at",
    )
    return {key: row[key] for key in fields}


def _head(connection: Connection, project: str) -> dict[str, Any]:
    row = (
        connection.execute(select(_heads).where(_heads.c.project == project))
        .mappings()
        .first()
    )
    if row is None:
        return {"project": project, "name": _BASELINE, "generation": 0}
    return dict(row)


def _version(
    connection: Connection, project: str, name: str, *, allow_digest: bool = False
) -> _Record:
    query = select(_versions).where(_versions.c.project == project)
    row = connection.execute(query.where(_versions.c.name == name)).mappings().first()
    if row is None and allow_digest and _DIGEST_NAME.fullmatch(name):
        # Identical specs can have independently saved names and provenance.
        row = (
            connection.execute(
                query.where(_versions.c.digest == name.lower())
                .order_by(_versions.c.name)
                .limit(1)
            )
            .mappings()
            .first()
        )
    if row is None:
        raise NotFound("saved version does not exist in this project")
    return row


def _session(connection: Connection, session_id: str, *, lock: bool = False) -> _Record:
    query = select(_sessions).where(
        _sessions.c.session_id == _label(session_id, "session ID")
    )
    if lock:
        query = query.with_for_update()
    row = connection.execute(query).mappings().first()
    if row is None:
        raise NotFound("session does not exist")
    return row


def _runner(connection: Connection, token: str, *, lock: bool = False) -> _Record:
    if not isinstance(token, str) or len(token) != 43 or not token.isascii():
        raise Unauthorized("invalid or expired runner capability")
    query = select(_sessions).where(_sessions.c.token_hash == _token_hash(token))
    if lock:
        query = query.with_for_update()
    row = connection.execute(query).mappings().first()
    if row is None or row["grant_expires_at"] <= int(time.time()):
        raise Unauthorized("invalid or expired runner capability")
    return row


def _lock_chat(connection: Connection, session_id: str, generation: int) -> None:
    session = _session(connection, session_id, lock=True)
    if (
        type(generation) is not int
        or session["runner_generation"] != generation
        or session["token_hash"] is None
    ):
        raise Unauthorized("chat runner generation is no longer active")


class Store:
    """Serve one installation. Keep the database URL and owner calls inside the controller."""

    def __init__(self, url: str):
        database_url = make_url(url)
        backend = database_url.get_backend_name()
        if backend not in {"sqlite", "postgresql"}:
            raise ValueError("the store requires SQLite or PostgreSQL")
        if backend == "sqlite" and (
            database_url.database in (None, "", ":memory:")
            or database_url.database.startswith("file::memory:")
            or database_url.query.get("mode") == "memory"
        ):
            raise ValueError("SQLite must use a durable database file")
        if database_url.drivername == "postgresql":
            database_url = database_url.set(drivername="postgresql+psycopg")
        self._engine = create_engine(database_url, hide_parameters=True)
        self._sqlite = backend == "sqlite"
        self._insert = sqlite_insert if self._sqlite else postgres_insert
        _metadata.create_all(self._engine)

    def close(self) -> None:
        self._engine.dispose()

    @contextmanager
    def _write(self) -> Iterator[Connection]:
        with self._engine.begin() as connection:
            if self._sqlite:
                # SQLite has no row locks. Reserve the writer before reading state.
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            yield connection

    def new(
        self,
        project: str,
        session_id: str,
        allowed_checks: list[str],
        mode: str = "project",
        version: str | None = None,
        frozen: bool = False,
    ) -> dict[str, Any]:
        project = _label(project, "project")
        session_id = _label(session_id, "session ID")
        if mode not in ("project", "clean", "saved"):
            raise ValueError("invalid session mode")
        if (mode == "saved") != (version is not None):
            raise ValueError("only Saved sessions require a version")
        if not isinstance(frozen, bool) or not isinstance(allowed_checks, list):
            raise ValueError(  # noqa: TRY004
                "expected a boolean frozen flag and a list of allowed checks"
            )
        checks = sorted({_label(check, "check name") for check in allowed_checks})

        with self._write() as connection:
            pinned_name = _BASELINE
            if mode == "saved":
                pinned_name = _label(version, "version name or digest")
            elif mode == "project":
                pinned_name = _head(connection, project)["name"]

            if pinned_name == _BASELINE:
                spec = baseline()
            else:
                pinned = _version(
                    connection, project, pinned_name, allow_digest=mode == "saved"
                )
                pinned_name = pinned["name"]
                spec = pinned["spec"]
                if pinned["digest"] != digest(spec):
                    raise ValueError("saved version digest mismatch")
            validate_spec(spec, set(checks))
            token, grant = _grant()
            row = {
                "session_id": session_id,
                "project": project,
                "mode": mode,
                "version": pinned_name,
                "frozen": frozen,
                "allowed_checks": checks,
                "base_spec": spec,
                "spec": spec,
                "digest": digest(spec),
                "draft_sequence": 0,
                "accepted_patches": 0,
                "runner_generation": 1,
                **grant,
            }
            created = connection.execute(
                self._insert(_sessions)
                .values(row)
                .on_conflict_do_nothing(index_elements=[_sessions.c.session_id])
                .returning(_sessions.c.session_id)
            ).scalar_one_or_none()
            if created is None:
                raise Conflict("session is already bound")
        return {**_snapshot(row), "token": token}

    def show(self, session_id: str) -> dict[str, Any]:
        with self._engine.connect() as connection:
            return _snapshot(_session(connection, session_id))

    def chat(
        self, session_id: str, *, before: int | None = None, limit: int = 30
    ) -> dict[str, Any]:
        """Read a page of retained turns and the session's current summary."""
        session_id = _label(session_id, "session ID")
        if type(limit) is not int or not 0 <= limit < 2**63:
            raise ValueError("chat limit must be a nonnegative integer")
        if before is not None and (
            type(before) is not int or not -(2**63) <= before < 2**63
        ):
            raise ValueError("chat cursor must be an integer")
        turns = select(_chat_turns).where(_chat_turns.c.session_id == session_id)
        if before is not None:
            turns = turns.where(_chat_turns.c.seq < before)
        page = turns.order_by(_chat_turns.c.seq.desc()).limit(limit).subquery()
        # One statement keeps the page and metadata consistent during a concurrent write.
        query = (
            select(
                _chats.c.turn_count,
                _chats.c.summary,
                _chats.c.through_seq,
                page.c.seq,
                page.c.prompt,
                page.c.answer,
            )
            .select_from(
                _sessions.outerjoin(_chats).outerjoin(
                    page, _chats.c.session_id == page.c.session_id
                )
            )
            .where(_sessions.c.session_id == session_id)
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
            _lock_chat(connection, session_id, generation)
            chat = _chats.c.session_id == session_id
            count = connection.scalar(select(_chats.c.turn_count).where(chat))
            updated_at_ns = time.time_ns()
            if count is None:
                seq = 1
                connection.execute(
                    insert(_chats).values(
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
                    update(_chats)
                    .where(chat)
                    .values(turn_count=seq, updated_at_ns=updated_at_ns)
                )
            connection.execute(
                insert(_chat_turns).values(
                    session_id=session_id, seq=seq, prompt=prompt, answer=answer
                )
            )

    def compact_chat(
        self, session_id: str, generation: int, through: int, summary: str
    ) -> None:
        """Record a summary through a turn, retaining the complete transcript."""
        if type(through) is not int or not 1 <= through < 2**63:
            raise ValueError("chat summary must cover a positive turn number")
        if not isinstance(summary, str):
            raise ValueError("chat summary must be text")  # noqa: TRY004
        with self._write() as connection:
            _lock_chat(connection, session_id, generation)
            applied = connection.execute(
                update(_chats)
                .where(
                    _chats.c.session_id == session_id,
                    _chats.c.through_seq <= through,
                    _chats.c.turn_count >= through,
                )
                .values(
                    through_seq=through, summary=summary, updated_at_ns=time.time_ns()
                )
            )
            if applied.rowcount != 1:
                raise Conflict("chat changed before compaction")

    def clear_chat(self, session_id: str, generation: int) -> None:
        with self._write() as connection:
            _lock_chat(connection, session_id, generation)
            connection.execute(
                delete(_chat_turns).where(_chat_turns.c.session_id == session_id)
            )
            connection.execute(delete(_chats).where(_chats.c.session_id == session_id))

    def chats(self, project: str) -> list[dict[str, Any]]:
        """List sessions in a project that have standalone chat activity."""
        project = _label(project, "project")
        query = (
            select(
                _sessions.c.session_id,
                _sessions.c.version,
                _sessions.c.mode,
                _sessions.c.frozen,
                _chats.c.turn_count.label("count"),
                _chats.c.through_seq.label("through"),
                _chats.c.title,
                _chats.c.updated_at_ns,
            )
            .select_from(_sessions.join(_chats))
            .where(_sessions.c.project == project)
            .order_by(_chats.c.updated_at_ns.desc(), _sessions.c.session_id)
        )
        with self._engine.connect() as connection:
            results = [dict(row) for row in connection.execute(query).mappings()]
        for chat in results:
            chat["updated_at"] = chat.pop("updated_at_ns") // 1_000_000_000
        return results

    def inspect(self, token: str) -> dict[str, Any]:
        with self._engine.connect() as connection:
            return _snapshot(_runner(connection, token))

    def refresh(self, session_id: str) -> dict[str, Any]:
        """Rotate a runner grant and return the existing pin and draft."""
        with self._write() as connection:
            session = _session(connection, session_id, lock=True)
            checks = set(session["allowed_checks"])
            validate_spec(session["base_spec"], checks)
            validate_spec(session["spec"], checks)
            if session["digest"] != digest(session["spec"]):
                raise ValueError("session draft digest mismatch")
            token, grant = _grant()
            changes = {**grant, "runner_generation": session["runner_generation"] + 1}
            self._update_session(connection, session, **changes)
        return {**_snapshot({**session, **changes}), "token": token}

    def revoke(self, session_id: str) -> dict[str, Any]:
        with self._write() as connection:
            session = _session(connection, session_id, lock=True)
            if session["token_hash"] is None:
                return _snapshot(session)
            changes = {
                "runner_generation": session["runner_generation"] + 1,
                "token_hash": None,
                "grant_expires_at": None,
            }
            self._update_session(connection, session, **changes)
        return _snapshot({**session, **changes})

    @staticmethod
    def _update_session(
        connection: Connection, session: _Record, **changes: Any
    ) -> None:
        connection.execute(
            update(_sessions)
            .where(_sessions.c.session_id == session["session_id"])
            .values(**changes)
        )

    def propose(self, token: str, patch: dict[str, Any]) -> dict[str, Any]:
        with self._write() as connection:
            session = _runner(connection, token, lock=True)
            if session["frozen"]:
                raise Conflict("session is frozen")
            if session["accepted_patches"] >= _MAX_PATCHES:
                raise Conflict("session patch limit reached")
            if (
                isinstance(patch, dict)
                and "base" in patch
                and patch["base"] != session["digest"]
            ):
                raise Conflict("patch base is stale")
            proposed = apply_patch(
                session["spec"], patch, set(session["allowed_checks"])
            )
            proposed_digest = digest(proposed)
            if proposed_digest == session["digest"]:
                raise ValueError("proposal leaves the draft unchanged")
            changes = {
                "spec": proposed,
                "digest": proposed_digest,
                "previous_spec": session["spec"],
                "draft_sequence": session["draft_sequence"] + 1,
                "accepted_patches": session["accepted_patches"] + 1,
            }
            self._update_session(connection, session, **changes)
        return _snapshot({**session, **changes})

    def revert(self, token: str, expected_digest: str) -> dict[str, Any]:
        with self._write() as connection:
            session = _runner(connection, token, lock=True)
            if session["frozen"]:
                raise Conflict("session is frozen")
            if session["digest"] != expected_digest:
                raise Conflict("draft changed before revert")
            previous = session["previous_spec"]
            if previous is None:
                raise Conflict("there is no previous draft to revert to")
            validate_spec(previous, set(session["allowed_checks"]))
            changes = {
                "spec": previous,
                "digest": digest(previous),
                "previous_spec": None,
                "draft_sequence": session["draft_sequence"] + 1,
            }
            self._update_session(connection, session, **changes)
        return _snapshot({**session, **changes})

    def save(self, session_id: str, name: str, expected_digest: str) -> dict[str, Any]:
        name = _label(name, "version name")
        if name == _BASELINE or _DIGEST_NAME.fullmatch(name):
            raise ValueError("the baseline and digest-shaped names are reserved")
        with self._write() as connection:
            session = _session(connection, session_id, lock=True)
            row = (
                connection.execute(
                    select(_versions).where(
                        _versions.c.project == session["project"],
                        _versions.c.name == name,
                    )
                )
                .mappings()
                .first()
            )
            if row is not None:
                return self._retry_save(row, session_id, expected_digest)
            if session["digest"] != expected_digest:
                raise Conflict("draft changed before save")
            validate_spec(session["spec"], set(session["allowed_checks"]))
            if digest(session["spec"]) != expected_digest:
                raise ValueError("session draft digest mismatch")
            values = {
                "project": session["project"],
                "name": name,
                "digest": expected_digest,
                "parent": session["version"],
                "parent_digest": digest(session["base_spec"]),
                "spec": session["spec"],
                "source_session": session_id,
                "saved_at": int(time.time()),
            }
            created = connection.execute(
                self._insert(_versions)
                .values(values)
                .on_conflict_do_nothing(
                    index_elements=[_versions.c.project, _versions.c.name]
                )
                .returning(_versions.c.name)
            ).scalar_one_or_none()
            if created is None:
                row = _version(connection, session["project"], name)
                return self._retry_save(row, session_id, expected_digest)
        return values

    @staticmethod
    def _retry_save(
        row: _Record, session_id: str, expected_digest: str
    ) -> dict[str, Any]:
        if row["source_session"] != session_id or row["digest"] != expected_digest:
            raise Conflict("version name is already in use")
        return dict(row)

    def versions(self, project: str) -> list[dict[str, Any]]:
        project = _label(project, "project")
        with self._engine.connect() as connection:
            rows = connection.execute(
                select(_versions)
                .where(_versions.c.project == project)
                .order_by(_versions.c.name)
            ).mappings()
            return [dict(row) for row in rows]

    def head(self, project: str) -> dict[str, Any]:
        project = _label(project, "project")
        with self._engine.connect() as connection:
            return _head(connection, project)

    def promote(
        self, project: str, name: str, expected_generation: int
    ) -> dict[str, Any]:
        project = _label(project, "project")
        name = _label(name, "version name")
        if (
            type(expected_generation) is not int
            or not 0 <= expected_generation < 2**63 - 1
        ):
            raise ValueError("expected generation must be a nonnegative integer")
        with self._write() as connection:
            if name != _BASELINE:
                version = _version(connection, project, name)
                source = _session(connection, version["source_session"])
                validate_spec(version["spec"], set(source["allowed_checks"]))
                if digest(version["spec"]) != version["digest"]:
                    raise ValueError("saved version digest mismatch")
            if expected_generation == 0:
                connection.execute(
                    self._insert(_heads)
                    .values(project=project, name=_BASELINE, generation=0)
                    .on_conflict_do_nothing(index_elements=[_heads.c.project])
                )
            previous = _head(connection, project)
            if previous["generation"] != expected_generation:
                raise Conflict("project head changed")
            result = {
                "project": project,
                "name": name,
                "generation": expected_generation + 1,
            }
            changed = connection.execute(
                update(_heads)
                .where(
                    _heads.c.project == project,
                    _heads.c.generation == expected_generation,
                )
                .values(name=name, generation=result["generation"])
                .returning(_heads.c.generation)
            ).scalar_one_or_none()
            if changed is None:
                raise Conflict("project head changed")
            connection.execute(
                insert(_head_events).values(
                    **result,
                    previous_name=previous["name"],
                    changed_at=int(time.time()),
                )
            )
        return result
