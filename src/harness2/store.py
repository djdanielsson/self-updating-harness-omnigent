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
    literal,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection, make_url

from . import learning
from .engine import apply_patch, baseline, digest, validate_spec


class Unauthorized(ValueError):
    """The runner capability is invalid, revoked or expired."""


class Conflict(ValueError):
    """The requested change conflicts with current controller state."""


class NotFound(ValueError):
    """The specified binding or version does not exist."""


_BASELINE = "baseline"
_GRANT_SECONDS = 12 * 60 * 60
_MAX_LABEL = 255
_MAX_BUNDLE_VERSIONS = 128
_PORTABLE_FIELDS = ("name", "digest", "parent", "parent_digest", "spec")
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

_imported_version_checks = Table(
    "h2_imported_version_checks",
    _metadata,
    Column("project", String(_MAX_LABEL), primary_key=True),
    Column("name", String(_MAX_LABEL), primary_key=True),
    Column("allowed_checks", JSON, nullable=False),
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

_learning_budgets = Table(
    "h2_learning_budgets",
    _metadata,
    Column(
        "session_id",
        String(_MAX_LABEL),
        ForeignKey(_sessions.c.session_id),
        primary_key=True,
    ),
    Column("budget", JSON, nullable=False),
    Column("usage", JSON, nullable=False),
)

_session_settings = Table(
    "h2_session_settings",
    _metadata,
    Column(
        "session_id",
        String(_MAX_LABEL),
        ForeignKey(_sessions.c.session_id),
        primary_key=True,
    ),
    Column("model", String(256), nullable=False),
    Column("reasoning_effort", String(16)),
    Column("updated_at_ns", BigInteger, nullable=False),
)

_draft_events = Table(
    "h2_draft_events",
    _metadata,
    Column(
        "session_id",
        String(_MAX_LABEL),
        ForeignKey(_sessions.c.session_id),
        primary_key=True,
    ),
    Column("sequence", Integer, primary_key=True),
    Column("kind", String(8), nullable=False),
    Column("previous_digest", String(_DIGEST_LENGTH), nullable=False),
    Column("digest", String(_DIGEST_LENGTH), nullable=False),
    Column("scopes", JSON, nullable=False),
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


def _version_name(value: str) -> str:
    name = _label(value, "version name")
    if name == _BASELINE or _DIGEST_NAME.fullmatch(name):
        raise ValueError("the baseline and digest-shaped names are reserved")
    return name


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _grant() -> tuple[str, dict[str, Any]]:
    token = secrets.token_urlsafe(32)
    return token, {
        "token_hash": _token_hash(token),
        "grant_expires_at": int(time.time()) + _GRANT_SECONDS,
    }


def _learning_state(session: _Record) -> dict[str, Any]:
    return {
        "budget": session.get("budget") or learning.learning_budget(),
        "usage": session.get("usage")
        or learning.learning_usage(session["accepted_patches"]),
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
    state = _learning_state(row)
    return {key: row[key] for key in fields} | {
        "learning_budget": state["budget"],
        "learning_usage": state["usage"],
    }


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


def _portable_version(
    connection: Connection,
    project: str,
    name: str,
    checks: set[str],
    *,
    allow_digest: bool = False,
) -> dict[str, Any]:
    if name == _BASELINE:
        spec = baseline()
        baseline_digest = digest(spec)
        row = {
            "name": name,
            "digest": baseline_digest,
            "parent": name,
            "parent_digest": baseline_digest,
            "spec": spec,
        }
    else:
        saved = _version(connection, project, name, allow_digest=allow_digest)
        row = {key: saved[key] for key in _PORTABLE_FIELDS}
    validate_spec(row["spec"], checks)
    if digest(row["spec"]) != row["digest"]:
        raise ValueError("saved version digest mismatch")
    return row


def _bundle_versions(name: str, bundle: dict, checks: set[str]) -> list[dict]:
    if (
        not isinstance(bundle, dict)
        or bundle.keys() != {"schema", "versions"}
        or type(bundle["schema"]) is not int
        or bundle["schema"] != 1
        or not isinstance(bundle["versions"], list)
        or not 1 <= len(bundle["versions"]) <= _MAX_BUNDLE_VERSIONS
    ):
        raise ValueError(
            f"version bundle must have schema 1 and 1 to {_MAX_BUNDLE_VERSIONS} versions"
        )
    versions = []
    seen = {_BASELINE}
    parent_name = _BASELINE
    parent_digest = digest(baseline())
    for entry in bundle["versions"]:
        if not isinstance(entry, dict) or entry.keys() != set(_PORTABLE_FIELDS):
            raise ValueError("invalid version bundle entry")
        if (
            entry["name"] == _BASELINE
            and len(bundle["versions"]) == 1
            and entry["digest"] == parent_digest
        ):
            entry_name = name
        else:
            entry_name = _version_name(entry["name"])
        validate_spec(entry["spec"], checks)
        if entry["digest"] != digest(entry["spec"]):
            raise ValueError("version bundle digest mismatch")
        if (
            entry_name in seen
            or entry["parent"] != parent_name
            or entry["parent_digest"] != parent_digest
        ):
            raise ValueError("version bundle ancestry is inconsistent")
        seen.add(entry_name)
        versions.append(entry | {"name": entry_name})
        parent_name, parent_digest = entry_name, entry["digest"]
    if any(entry["name"] == name for entry in versions[:-1]):
        raise Conflict("import name matches an ancestor")
    versions[-1]["name"] = name
    return versions


def _session(connection: Connection, session_id: str, *, lock: bool = False) -> _Record:
    query = (select(_sessions).with_for_update() if lock else _session_query()).where(
        _sessions.c.session_id == _label(session_id, "session ID")
    )
    row = connection.execute(query).mappings().first()
    if row is None:
        raise NotFound("session does not exist")
    return _locked_learning_state(connection, row) if lock else row


def _runner(connection: Connection, token: str, *, lock: bool = False) -> _Record:
    if not isinstance(token, str) or len(token) != 43 or not token.isascii():
        raise Unauthorized("invalid or expired runner capability")
    query = (select(_sessions).with_for_update() if lock else _session_query()).where(
        _sessions.c.token_hash == _token_hash(token)
    )
    row = connection.execute(query).mappings().first()
    if row is None or row["grant_expires_at"] <= int(time.time()):
        raise Unauthorized("invalid or expired runner capability")
    return _locked_learning_state(connection, row) if lock else row


def _session_query():
    return select(
        _sessions, _learning_budgets.c.budget, _learning_budgets.c.usage
    ).select_from(_sessions.outerjoin(_learning_budgets))


def _locked_learning_state(connection: Connection, session: _Record) -> _Record:
    # Read budget usage after acquiring the session lock. PostgreSQL can start
    # a locking statement's snapshot before a competing writer commits.
    state = (
        connection.execute(
            select(_learning_budgets.c.budget, _learning_budgets.c.usage).where(
                _learning_budgets.c.session_id == session["session_id"]
            )
        )
        .mappings()
        .first()
    )
    return dict(session) | dict(state or {})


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
        learning_budget: int | dict[str, int] | None = None,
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
        state = {
            "budget": learning.learning_budget(learning_budget),
            "usage": learning.learning_usage(),
        }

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
            self._create_session(connection, row, state)
        return {**_snapshot(row | state), "token": token}

    def _create_session(self, connection: Connection, row: dict, state: dict) -> None:
        created = connection.execute(
            self._insert(_sessions)
            .values(row)
            .on_conflict_do_nothing(index_elements=[_sessions.c.session_id])
            .returning(_sessions.c.session_id)
        ).scalar_one_or_none()
        if created is None:
            raise Conflict("session is already bound")
        self._set_learning_state(connection, row["session_id"], state)

    def _set_learning_state(
        self, connection: Connection, session_id: str, state: dict
    ) -> None:
        connection.execute(
            self._insert(_learning_budgets)
            .values(session_id=session_id, **state)
            .on_conflict_do_update(
                index_elements=[_learning_budgets.c.session_id], set_=state
            )
        )

    def show(self, session_id: str) -> dict[str, Any]:
        with self._engine.connect() as connection:
            return _snapshot(_session(connection, session_id))

    def fork(
        self,
        project: str,
        session_id: str,
        source_version: str,
        allowed_checks: list[str],
        *,
        frozen: bool = False,
        learning_budget: int | dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """Start a private branch on a saved version without moving the project head."""
        return self.new(
            project,
            session_id,
            allowed_checks,
            mode="saved",
            version=source_version,
            frozen=frozen,
            learning_budget=learning_budget,
        )

    def fork_chat(
        self, session_id: str, new_id: str, *, frozen: bool = False
    ) -> dict[str, Any]:
        """Copy a complete standalone chat and its draft into a new session."""
        new_id = _label(new_id, "session ID")
        if type(frozen) is not bool:
            raise ValueError("frozen must be a boolean")
        with self._write() as connection:
            source = _session(connection, session_id, lock=True)
            checks = set(source["allowed_checks"])
            for spec in (source["base_spec"], source["spec"], source["previous_spec"]):
                if spec is not None:
                    validate_spec(spec, checks)
            if digest(source["spec"]) != source["digest"]:
                raise ValueError("session draft digest mismatch")
            token, grant = _grant()
            row = {column.name: source[column.name] for column in _sessions.columns}
            row.update(
                session_id=new_id,
                frozen=frozen or source["frozen"],
                runner_generation=1,
                **grant,
            )
            state = _learning_state(source)
            self._create_session(connection, row, state)
            chat = (
                connection.execute(
                    select(_chats).where(_chats.c.session_id == session_id)
                )
                .mappings()
                .first()
            )
            if chat is not None:
                connection.execute(
                    insert(_chats).values(
                        dict(chat)
                        | {"session_id": new_id, "updated_at_ns": time.time_ns()}
                    )
                )
                connection.execute(
                    insert(_chat_turns).from_select(
                        ["session_id", "seq", "prompt", "answer"],
                        select(
                            literal(new_id),
                            _chat_turns.c.seq,
                            _chat_turns.c.prompt,
                            _chat_turns.c.answer,
                        ).where(_chat_turns.c.session_id == session_id),
                    )
                )
            settings = (
                connection.execute(
                    select(_session_settings).where(
                        _session_settings.c.session_id == session_id
                    )
                )
                .mappings()
                .first()
            )
            if settings is not None:
                connection.execute(
                    insert(_session_settings).values(
                        dict(settings)
                        | {"session_id": new_id, "updated_at_ns": time.time_ns()}
                    )
                )
            connection.execute(
                insert(_draft_events).from_select(
                    [
                        "session_id",
                        "sequence",
                        "kind",
                        "previous_digest",
                        "digest",
                        "scopes",
                        "changed_at",
                    ],
                    select(literal(new_id), *list(_draft_events.columns)[1:]).where(
                        _draft_events.c.session_id == session_id
                    ),
                )
            )
        return {**_snapshot(row | state), "token": token}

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
            self._append_locked(connection, session_id, prompt, answer)

    @staticmethod
    def _append_locked(
        connection: Connection, session_id: str, prompt: str, answer: str
    ) -> int:
        """Append under the same session lock as the optional recovery journal."""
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
        return seq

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
            _lock_chat(connection, session_id, generation)
            changed = connection.execute(
                update(_chats)
                .where(_chats.c.session_id == session_id)
                .values(title=title.strip(), updated_at_ns=time.time_ns())
            )
            if changed.rowcount != 1:
                raise NotFound("chat has no saved turns")

    def clear_chat(self, session_id: str, generation: int) -> None:
        with self._write() as connection:
            _lock_chat(connection, session_id, generation)
            connection.execute(
                delete(_chat_turns).where(_chat_turns.c.session_id == session_id)
            )
            connection.execute(delete(_chats).where(_chats.c.session_id == session_id))

    def model_settings(self, session_id: str) -> dict[str, Any] | None:
        """Read the model and thinking level last selected for a session."""
        session_id = _label(session_id, "session ID")
        with self._engine.connect() as connection:
            row = (
                connection.execute(
                    select(_session_settings).where(
                        _session_settings.c.session_id == session_id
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
        session_id = _label(session_id, "session ID")
        if (
            not isinstance(model, str)
            or not model.strip()
            or len(model) > 256
            or not model.isprintable()
        ):
            raise ValueError("invalid model ID")
        if reasoning_effort is not None and (
            not isinstance(reasoning_effort, str)
            or not reasoning_effort.isprintable()
            or len(reasoning_effort) > 16
        ):
            raise ValueError("invalid thinking level")
        values = {
            "session_id": session_id,
            "model": model,
            "reasoning_effort": reasoning_effort,
            "updated_at_ns": time.time_ns(),
        }
        with self._write() as connection:
            _session(connection, session_id)
            connection.execute(
                self._insert(_session_settings)
                .values(values)
                .on_conflict_do_update(
                    index_elements=[_session_settings.c.session_id],
                    set_={
                        key: value
                        for key, value in values.items()
                        if key != "session_id"
                    },
                )
            )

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

    def refresh(
        self, session_id: str, *, expected_generation: int | None = None
    ) -> dict[str, Any]:
        """Rotate a runner grant and return the existing pin and draft."""
        with self._write() as connection:
            session = _session(connection, session_id, lock=True)
            if (
                expected_generation is not None
                and session["runner_generation"] != expected_generation
            ):
                raise Conflict("runner generation changed")
            checks = set(session["allowed_checks"])
            validate_spec(session["base_spec"], checks)
            validate_spec(session["spec"], checks)
            if session["digest"] != digest(session["spec"]):
                raise ValueError("session draft digest mismatch")
            token, grant = _grant()
            changes = {**grant, "runner_generation": session["runner_generation"] + 1}
            self._update_session(connection, session, **changes)
        return {**_snapshot({**session, **changes}), "token": token}

    def revoke(
        self, session_id: str, *, expected_generation: int | None = None
    ) -> dict[str, Any]:
        with self._write() as connection:
            session = _session(connection, session_id, lock=True)
            if (
                expected_generation is not None
                and session["runner_generation"] != expected_generation
            ):
                raise Conflict("runner generation changed")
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
            state = _learning_state(session)
            if state["usage"]["total"] >= state["budget"]["total"]:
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
            try:
                usage, scopes = learning.charge(
                    state["budget"], state["usage"], session["spec"], proposed
                )
            except learning.LearningLimit as error:
                raise Conflict(str(error)) from error
            state["usage"] = usage
            changes = {
                "spec": proposed,
                "digest": proposed_digest,
                "previous_spec": session["spec"],
                "draft_sequence": session["draft_sequence"] + 1,
                "accepted_patches": session["accepted_patches"] + 1,
            }
            self._update_session(connection, session, **changes)
            self._set_learning_state(connection, session["session_id"], state)
            self._record_draft_event(connection, session, changes, "proposal", scopes)
        return _snapshot({**session, **changes, **state})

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
            self._record_draft_event(connection, session, changes, "revert", [])
        return _snapshot({**session, **changes})

    @staticmethod
    def _record_draft_event(
        connection: Connection,
        before: _Record,
        after: _Record,
        kind: str,
        scopes: list[str],
    ) -> None:
        connection.execute(
            insert(_draft_events).values(
                session_id=before["session_id"],
                sequence=after["draft_sequence"],
                kind=kind,
                previous_digest=before["digest"],
                digest=after["digest"],
                scopes=scopes,
                changed_at=int(time.time()),
            )
        )

    def draft_history(self, session_id: str) -> list[dict[str, Any]]:
        """List accepted proposals and reverts in draft revision order."""
        with self._engine.connect() as connection:
            _session(connection, session_id)
            rows = connection.execute(
                select(_draft_events)
                .where(_draft_events.c.session_id == session_id)
                .order_by(_draft_events.c.sequence)
            ).mappings()
            return [dict(row) for row in rows]

    def save(self, session_id: str, name: str, expected_digest: str) -> dict[str, Any]:
        name = _version_name(name)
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

    def history(self, project: str) -> dict[str, Any]:
        """Show immutable version ancestry and the ordered project-head changes."""
        project = _label(project, "project")
        with self._engine.connect() as connection:
            head = _head(connection, project)
            versions = connection.execute(
                select(_versions)
                .where(_versions.c.project == project)
                .order_by(_versions.c.saved_at, _versions.c.name)
            ).mappings()
            records = [
                {key: value for key, value in row.items() if key != "spec"}
                for row in versions
            ]
            events = connection.execute(
                select(_head_events)
                .where(
                    _head_events.c.project == project,
                    _head_events.c.generation <= head["generation"],
                )
                .order_by(_head_events.c.generation)
            ).mappings()
            return {
                "head": head,
                "versions": records,
                "events": [dict(row) for row in events],
            }

    def export_version(
        self, project: str, name: str, allowed_checks: set[str]
    ) -> dict[str, Any]:
        """Export a saved snapshot and its named ancestors without the check catalog."""
        project = _label(project, "project")
        name = _label(name, "version name or digest")
        versions = []
        seen = set()
        with self._engine.connect() as connection:
            current = _portable_version(
                connection, project, name, allowed_checks, allow_digest=True
            )
            while True:
                if len(versions) >= _MAX_BUNDLE_VERSIONS or current["name"] in seen:
                    raise ValueError(
                        "version ancestry is cyclic or exceeds the export limit"
                    )
                versions.append(current)
                seen.add(current["name"])
                if current["name"] == _BASELINE:
                    break
                parent = _portable_version(
                    connection, project, current["parent"], allowed_checks
                )
                if current["parent_digest"] != parent["digest"]:
                    raise ValueError("saved parent digest mismatch")
                if parent["name"] == _BASELINE:
                    break
                current = parent
        return {"schema": 1, "versions": list(reversed(versions))}

    def import_version(
        self, project: str, name: str, bundle: dict, allowed_checks: set[str]
    ) -> dict[str, Any]:
        """Validate and import an immutable branch using the destination catalog."""
        project = _label(project, "project")
        versions = _bundle_versions(_version_name(name), bundle, allowed_checks)
        checks = sorted(allowed_checks)
        with self._write() as connection:
            for version in versions:
                values = version | {
                    "project": project,
                    "source_session": "",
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
                    existing = _version(connection, project, version["name"])
                    if any(existing[key] != version[key] for key in _PORTABLE_FIELDS):
                        raise Conflict(
                            f"version name is already in use: {version['name']}"
                        )
                    values = dict(existing)
                else:
                    connection.execute(
                        insert(_imported_version_checks).values(
                            project=project,
                            name=version["name"],
                            allowed_checks=checks,
                        )
                    )
        return values

    def evaluate(
        self, project: str, name: str, fixtures: list[dict], allowed_checks: set[str]
    ) -> dict[str, Any]:
        """Compare a saved version with its recorded parent using planning fixtures."""
        project = _label(project, "project")
        name = _label(name, "version name or digest")
        with self._engine.connect() as connection:
            candidate = _portable_version(
                connection, project, name, allowed_checks, allow_digest=True
            )
            parent = _portable_version(
                connection, project, candidate["parent"], allowed_checks
            )
        if candidate["parent_digest"] != parent["digest"]:
            raise ValueError("saved parent digest mismatch")
        report = learning.evaluate_fixtures(
            parent["spec"], candidate["spec"], fixtures, allowed_checks
        )
        return report | {
            "parent": parent["name"],
            "parent_digest": parent["digest"],
            "candidate": candidate["name"],
            "candidate_digest": candidate["digest"],
        }

    def rollback(self, project: str, expected_generation: int) -> dict[str, Any]:
        """Restore the previous project head if the reviewed generation still matches."""
        project = _label(project, "project")
        if (
            type(expected_generation) is not int
            or not 1 <= expected_generation < 2**63 - 1
        ):
            raise ValueError("rollback requires a positive expected generation")
        with self._engine.connect() as connection:
            if _head(connection, project)["generation"] != expected_generation:
                raise Conflict("project head changed")
            previous = connection.scalar(
                select(_head_events.c.previous_name).where(
                    _head_events.c.project == project,
                    _head_events.c.generation == expected_generation,
                )
            )
        if previous is None:
            raise NotFound("previous project head is unavailable")
        return self.promote(project, previous, expected_generation)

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
                if version["source_session"]:
                    checks = _session(connection, version["source_session"])[
                        "allowed_checks"
                    ]
                else:
                    checks = connection.scalar(
                        select(_imported_version_checks.c.allowed_checks).where(
                            _imported_version_checks.c.project == project,
                            _imported_version_checks.c.name == name,
                        )
                    )
                    if checks is None:
                        raise NotFound(
                            "imported version's check authorization is unavailable"
                        )
                validate_spec(version["spec"], set(checks))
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
