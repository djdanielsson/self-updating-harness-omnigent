"""Shared database metadata, tables and record helpers for Harness² storage.

The installation store, the chat transcript store and the recovery journal all
read the same rows, so the schema and the capability checks live here rather
than in any one of them.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import time
from collections.abc import Mapping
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
    select,
)
from sqlalchemy.engine import Connection

from . import learning

BASELINE = "baseline"
GRANT_SECONDS = 12 * 60 * 60
MAX_LABEL = 255
DIGEST_LENGTH = 64
DIGEST_NAME = re.compile(r"[0-9a-fA-F]{64}")
Record = Mapping[str, Any]


class Unauthorized(ValueError):
    """The runner capability is invalid, revoked or expired."""


class Conflict(ValueError):
    """The requested change conflicts with current controller state."""


class NotFound(ValueError):
    """The specified binding or version does not exist."""


metadata = MetaData()

sessions = Table(
    "h2_sessions",
    metadata,
    Column("session_id", String(MAX_LABEL), primary_key=True),
    Column("project", String(MAX_LABEL), nullable=False),
    Column("mode", String(8), nullable=False),
    Column("version", String(MAX_LABEL), nullable=False),
    Column("frozen", Boolean, nullable=False),
    Column("allowed_checks", JSON, nullable=False),
    Column("base_spec", JSON, nullable=False),
    Column("spec", JSON, nullable=False),
    Column("digest", String(DIGEST_LENGTH), nullable=False),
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

versions = Table(
    "h2_versions",
    metadata,
    Column("project", String(MAX_LABEL), primary_key=True),
    Column("name", String(MAX_LABEL), primary_key=True),
    Column("digest", String(DIGEST_LENGTH), nullable=False),
    Column("parent", String(MAX_LABEL), nullable=False),
    Column("parent_digest", String(DIGEST_LENGTH), nullable=False),
    Column("spec", JSON, nullable=False),
    Column("allowed_checks", JSON, nullable=False),
    Column("source_session", String(MAX_LABEL), nullable=False),
    Column("saved_at", BigInteger, nullable=False),
)

heads = Table(
    "h2_heads",
    metadata,
    Column("project", String(MAX_LABEL), primary_key=True),
    Column("name", String(MAX_LABEL), nullable=False),
    Column("generation", BigInteger, nullable=False),
    CheckConstraint("generation >= 0"),
)

head_events = Table(
    "h2_head_events",
    metadata,
    Column("project", String(MAX_LABEL), primary_key=True),
    Column("generation", BigInteger, primary_key=True),
    Column("previous_name", String(MAX_LABEL), nullable=False),
    Column("name", String(MAX_LABEL), nullable=False),
    Column("changed_at", BigInteger, nullable=False),
)

learning_budgets = Table(
    "h2_learning_budgets",
    metadata,
    Column(
        "session_id",
        String(MAX_LABEL),
        ForeignKey(sessions.c.session_id),
        primary_key=True,
    ),
    Column("budget", JSON, nullable=False),
    Column("usage", JSON, nullable=False),
)

session_settings = Table(
    "h2_session_settings",
    metadata,
    Column(
        "session_id",
        String(MAX_LABEL),
        ForeignKey(sessions.c.session_id),
        primary_key=True,
    ),
    Column("model", String(256), nullable=False),
    Column("reasoning_effort", String(16)),
    Column("updated_at_ns", BigInteger, nullable=False),
)

draft_events = Table(
    "h2_draft_events",
    metadata,
    Column(
        "session_id",
        String(MAX_LABEL),
        ForeignKey(sessions.c.session_id),
        primary_key=True,
    ),
    Column("sequence", Integer, primary_key=True),
    Column("kind", String(8), nullable=False),
    Column("previous_digest", String(DIGEST_LENGTH), nullable=False),
    Column("digest", String(DIGEST_LENGTH), nullable=False),
    Column("scopes", JSON, nullable=False),
    Column("changed_at", BigInteger, nullable=False),
)

chats = Table(
    "h2_chats",
    metadata,
    Column(
        "session_id",
        String(MAX_LABEL),
        ForeignKey(sessions.c.session_id),
        primary_key=True,
    ),
    Column("turn_count", BigInteger, nullable=False),
    Column("summary", Text, nullable=False),
    Column("through_seq", BigInteger, nullable=False),
    Column("title", String(80), nullable=False),
    Column("updated_at_ns", BigInteger, nullable=False),
    CheckConstraint("turn_count >= 1 AND through_seq BETWEEN 0 AND turn_count"),
)

chat_turns = Table(
    "h2_chat_turns",
    metadata,
    Column(
        "session_id",
        String(MAX_LABEL),
        ForeignKey(chats.c.session_id),
        primary_key=True,
    ),
    Column("seq", BigInteger, primary_key=True),
    Column("prompt", Text, nullable=False),
    Column("answer", Text, nullable=False),
    CheckConstraint("seq >= 1"),
)


def label(value: str, description: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_LABEL
        or not value.isprintable()
        or value.strip() != value
    ):
        raise ValueError(f"invalid {description}")
    return value


def version_name(value: str) -> str:
    name = label(value, "version name")
    if name == BASELINE or DIGEST_NAME.fullmatch(name):
        raise ValueError("the baseline and digest-shaped names are reserved")
    return name


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def grant() -> tuple[str, dict[str, Any]]:
    token = secrets.token_urlsafe(32)
    return token, {
        "token_hash": token_hash(token),
        "grant_expires_at": int(time.time()) + GRANT_SECONDS,
    }


def learning_state(session: Record) -> dict[str, Any]:
    # Sessions recorded before a scope existed lack its counter in stored
    # usage; fill every known scope in so charging never sees a missing key.
    usage = learning.learning_usage(session["accepted_patches"])
    usage.update(session.get("usage") or {})
    return {
        "budget": session.get("budget") or learning.learning_budget(),
        "usage": usage,
    }


def snapshot(row: Record) -> dict[str, Any]:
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
    state = learning_state(row)
    return {key: row[key] for key in fields} | {
        "learning_budget": state["budget"],
        "learning_usage": state["usage"],
    }


def session_record(
    connection: Connection, session_id: str, *, lock: bool = False
) -> Record:
    query = (select(sessions).with_for_update() if lock else session_query()).where(
        sessions.c.session_id == label(session_id, "session ID")
    )
    row = connection.execute(query).mappings().first()
    if row is None:
        raise NotFound("session does not exist")
    return locked_learning_state(connection, row) if lock else row


def runner(connection: Connection, token: str, *, lock: bool = False) -> Record:
    if not isinstance(token, str) or len(token) != 43 or not token.isascii():
        raise Unauthorized("invalid or expired runner capability")
    query = (select(sessions).with_for_update() if lock else session_query()).where(
        sessions.c.token_hash == token_hash(token)
    )
    row = connection.execute(query).mappings().first()
    if row is None or row["grant_expires_at"] <= int(time.time()):
        raise Unauthorized("invalid or expired runner capability")
    return locked_learning_state(connection, row) if lock else row


def session_query():
    return select(
        sessions, learning_budgets.c.budget, learning_budgets.c.usage
    ).select_from(sessions.outerjoin(learning_budgets))


def locked_learning_state(connection: Connection, session: Record) -> Record:
    # Read budget usage after acquiring the session lock. PostgreSQL can start
    # a locking statement's snapshot before a competing writer commits.
    state = (
        connection.execute(
            select(learning_budgets.c.budget, learning_budgets.c.usage).where(
                learning_budgets.c.session_id == session["session_id"]
            )
        )
        .mappings()
        .first()
    )
    return dict(session) | dict(state or {})


def lock_chat(connection: Connection, session_id: str, generation: int) -> None:
    session = session_record(connection, session_id, lock=True)
    if (
        type(generation) is not int
        or session["runner_generation"] != generation
        or session["token_hash"] is None
    ):
        raise Unauthorized("chat runner generation is no longer active")
