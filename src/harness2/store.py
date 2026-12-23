"""Trusted storage for immutable versions, private drafts, and standalone chats."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import create_engine, insert, inspect, select, text, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection, Engine, make_url

from . import learning
from .chat import ChatStore
from .engine import apply_patch, baseline, digest, validate_spec
from .schema import (
    BASELINE,
    DIGEST_NAME,
    Conflict,
    NotFound,
    Record,
    draft_events,
    head_events,
    heads,
    label,
    learning_budgets,
    learning_state,
    metadata,
    runner,
    session_record,
    sessions,
    snapshot,
    version_name,
    versions,
)
from .schema import grant as new_grant

_MAX_BUNDLE_VERSIONS = 128
_PORTABLE_FIELDS = ("name", "digest", "parent", "parent_digest", "spec")


def _head(connection: Connection, project: str) -> dict[str, Any]:
    row = (
        connection.execute(select(heads).where(heads.c.project == project))
        .mappings()
        .first()
    )
    if row is None:
        return {"project": project, "name": BASELINE, "generation": 0}
    return dict(row)


def _version(
    connection: Connection, project: str, name: str, *, allow_digest: bool = False
) -> Record:
    query = select(versions).where(versions.c.project == project)
    row = connection.execute(query.where(versions.c.name == name)).mappings().first()
    if row is None and allow_digest and DIGEST_NAME.fullmatch(name):
        # Identical specs can have independently saved names and provenance.
        row = (
            connection.execute(
                query.where(versions.c.digest == name.lower())
                .order_by(versions.c.name)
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
    if name == BASELINE:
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
    branch = []
    seen = {BASELINE}
    parent_name = BASELINE
    parent_digest = digest(baseline())
    for entry in bundle["versions"]:
        if not isinstance(entry, dict) or entry.keys() != set(_PORTABLE_FIELDS):
            raise ValueError("invalid version bundle entry")
        if (
            entry["name"] == BASELINE
            and len(bundle["versions"]) == 1
            and entry["digest"] == parent_digest
        ):
            entry_name = name
        else:
            entry_name = version_name(entry["name"])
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
        branch.append(entry | {"name": entry_name})
        parent_name, parent_digest = entry_name, entry["digest"]
    if any(entry["name"] == name for entry in branch[:-1]):
        raise Conflict("import name matches an ancestor")
    branch[-1]["name"] = name
    return branch


class Store(ChatStore):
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
        metadata.create_all(self._engine)
        self._upgrade()

    def _upgrade(self) -> None:
        """Add columns introduced after this database was first created."""
        inspector = inspect(self._engine)
        if "h2_versions" not in inspector.get_table_names():
            return
        columns = {column["name"] for column in inspector.get_columns("h2_versions")}
        if "allowed_checks" in columns:
            return
        legacy = "h2_imported_version_checks" in inspector.get_table_names()
        with self._engine.begin() as connection:
            connection.exec_driver_sql(
                "ALTER TABLE h2_versions ADD COLUMN allowed_checks JSON"
            )
            saved_versions = (
                connection.execute(
                    select(
                        versions.c.project,
                        versions.c.name,
                        versions.c.source_session,
                    )
                )
                .mappings()
                .all()
            )
            for version in saved_versions:
                checks = None
                if version["source_session"]:
                    checks = connection.scalar(
                        select(sessions.c.allowed_checks).where(
                            sessions.c.session_id == version["source_session"]
                        )
                    )
                if checks is None and legacy:
                    checks = connection.scalar(
                        text(
                            "SELECT allowed_checks FROM h2_imported_version_checks"
                            " WHERE project = :project AND name = :name"
                        ),
                        {"project": version["project"], "name": version["name"]},
                    )
                    if isinstance(checks, str):
                        checks = json.loads(checks)
                if checks is None:
                    raise ValueError(
                        "cannot upgrade a saved version without check authorization"
                    )
                connection.execute(
                    update(versions)
                    .where(
                        versions.c.project == version["project"],
                        versions.c.name == version["name"],
                    )
                    .values(allowed_checks=checks)
                )
            if legacy:
                connection.exec_driver_sql("DROP TABLE h2_imported_version_checks")

    def close(self) -> None:
        self._engine.dispose()

    @property
    def engine(self) -> Engine:
        """The installation's database engine for storage-layer components."""
        return self._engine

    @contextmanager
    def write(self) -> Iterator[Connection]:
        """Open one write transaction for storage-layer components."""
        with self._write() as connection:
            yield connection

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
        project = label(project, "project")
        session_id = label(session_id, "session ID")
        if mode not in ("project", "clean", "saved"):
            raise ValueError("invalid session mode")
        if (mode == "saved") != (version is not None):
            raise ValueError("only Saved sessions require a version")
        if not isinstance(frozen, bool) or not isinstance(allowed_checks, list):
            raise ValueError(  # noqa: TRY004
                "expected a boolean frozen flag and a list of allowed checks"
            )
        checks = sorted({label(check, "check name") for check in allowed_checks})
        state = {
            "budget": learning.learning_budget(learning_budget),
            "usage": learning.learning_usage(),
        }

        with self._write() as connection:
            pinned_name = BASELINE
            if mode == "saved":
                pinned_name = label(version, "version name or digest")
            elif mode == "project":
                pinned_name = _head(connection, project)["name"]

            if pinned_name == BASELINE:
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
            token, grant = new_grant()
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
        return {**snapshot(row | state), "token": token}

    def _create_session(self, connection: Connection, row: dict, state: dict) -> None:
        created = connection.execute(
            self._insert(sessions)
            .values(row)
            .on_conflict_do_nothing(index_elements=[sessions.c.session_id])
            .returning(sessions.c.session_id)
        ).scalar_one_or_none()
        if created is None:
            raise Conflict("session is already bound")
        self._set_learning_state(connection, row["session_id"], state)

    def _set_learning_state(
        self, connection: Connection, session_id: str, state: dict
    ) -> None:
        connection.execute(
            self._insert(learning_budgets)
            .values(session_id=session_id, **state)
            .on_conflict_do_update(
                index_elements=[learning_budgets.c.session_id], set_=state
            )
        )

    def show(self, session_id: str) -> dict[str, Any]:
        with self._engine.connect() as connection:
            return snapshot(session_record(connection, session_id))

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

    def inspect(self, token: str) -> dict[str, Any]:
        with self._engine.connect() as connection:
            return snapshot(runner(connection, token))

    def refresh(
        self, session_id: str, *, expected_generation: int | None = None
    ) -> dict[str, Any]:
        """Rotate a runner grant and return the existing pin and draft."""
        with self._write() as connection:
            session = session_record(connection, session_id, lock=True)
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
            token, grant = new_grant()
            changes = {**grant, "runner_generation": session["runner_generation"] + 1}
            self._update_session(connection, session, **changes)
        return {**snapshot({**session, **changes}), "token": token}

    def revoke(
        self, session_id: str, *, expected_generation: int | None = None
    ) -> dict[str, Any]:
        with self._write() as connection:
            session = session_record(connection, session_id, lock=True)
            if (
                expected_generation is not None
                and session["runner_generation"] != expected_generation
            ):
                raise Conflict("runner generation changed")
            if session["token_hash"] is None:
                return snapshot(session)
            changes = {
                "runner_generation": session["runner_generation"] + 1,
                "token_hash": None,
                "grant_expires_at": None,
            }
            self._update_session(connection, session, **changes)
        return snapshot({**session, **changes})

    @staticmethod
    def _update_session(
        connection: Connection, session: Record, **changes: Any
    ) -> None:
        connection.execute(
            update(sessions)
            .where(sessions.c.session_id == session["session_id"])
            .values(**changes)
        )

    def propose(self, token: str, patch: dict[str, Any]) -> dict[str, Any]:
        with self._write() as connection:
            session = runner(connection, token, lock=True)
            if session["frozen"]:
                raise Conflict("session is frozen")
            state = learning_state(session)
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
        return snapshot({**session, **changes, **state})

    def revert(self, token: str, expected_digest: str) -> dict[str, Any]:
        with self._write() as connection:
            session = runner(connection, token, lock=True)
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
        return snapshot({**session, **changes})

    @staticmethod
    def _record_draft_event(
        connection: Connection,
        before: Record,
        after: Record,
        kind: str,
        scopes: list[str],
    ) -> None:
        connection.execute(
            insert(draft_events).values(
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
            session_record(connection, session_id)
            rows = connection.execute(
                select(draft_events)
                .where(draft_events.c.session_id == session_id)
                .order_by(draft_events.c.sequence)
            ).mappings()
            return [dict(row) for row in rows]

    def save(self, session_id: str, name: str, expected_digest: str) -> dict[str, Any]:
        name = version_name(name)
        with self._write() as connection:
            session = session_record(connection, session_id, lock=True)
            row = (
                connection.execute(
                    select(versions).where(
                        versions.c.project == session["project"],
                        versions.c.name == name,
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
                "allowed_checks": session["allowed_checks"],
                "source_session": session_id,
                "saved_at": int(time.time()),
            }
            created = connection.execute(
                self._insert(versions)
                .values(values)
                .on_conflict_do_nothing(
                    index_elements=[versions.c.project, versions.c.name]
                )
                .returning(versions.c.name)
            ).scalar_one_or_none()
            if created is None:
                row = _version(connection, session["project"], name)
                return self._retry_save(row, session_id, expected_digest)
        return values

    @staticmethod
    def _retry_save(
        row: Record, session_id: str, expected_digest: str
    ) -> dict[str, Any]:
        if row["source_session"] != session_id or row["digest"] != expected_digest:
            raise Conflict("version name is already in use")
        return dict(row)

    def versions(self, project: str) -> list[dict[str, Any]]:
        project = label(project, "project")
        with self._engine.connect() as connection:
            rows = connection.execute(
                select(versions)
                .where(versions.c.project == project)
                .order_by(versions.c.name)
            ).mappings()
            return [dict(row) for row in rows]

    def history(self, project: str) -> dict[str, Any]:
        """Show immutable version ancestry and the ordered project-head changes."""
        project = label(project, "project")
        with self._engine.connect() as connection:
            head = _head(connection, project)
            rows = connection.execute(
                select(versions)
                .where(versions.c.project == project)
                .order_by(versions.c.saved_at, versions.c.name)
            ).mappings()
            records = [
                {key: value for key, value in row.items() if key != "spec"}
                for row in rows
            ]
            events = connection.execute(
                select(head_events)
                .where(
                    head_events.c.project == project,
                    head_events.c.generation <= head["generation"],
                )
                .order_by(head_events.c.generation)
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
        project = label(project, "project")
        name = label(name, "version name or digest")
        ancestry = []
        seen = set()
        with self._engine.connect() as connection:
            current = _portable_version(
                connection, project, name, allowed_checks, allow_digest=True
            )
            while True:
                if len(ancestry) >= _MAX_BUNDLE_VERSIONS or current["name"] in seen:
                    raise ValueError(
                        "version ancestry is cyclic or exceeds the export limit"
                    )
                ancestry.append(current)
                seen.add(current["name"])
                if current["name"] == BASELINE:
                    break
                parent = _portable_version(
                    connection, project, current["parent"], allowed_checks
                )
                if current["parent_digest"] != parent["digest"]:
                    raise ValueError("saved parent digest mismatch")
                if parent["name"] == BASELINE:
                    break
                current = parent
        return {"schema": 1, "versions": list(reversed(ancestry))}

    def import_version(
        self, project: str, name: str, bundle: dict, allowed_checks: set[str]
    ) -> dict[str, Any]:
        """Validate and import an immutable branch using the destination catalog."""
        project = label(project, "project")
        branch = _bundle_versions(version_name(name), bundle, allowed_checks)
        checks = sorted(allowed_checks)
        with self._write() as connection:
            for version in branch:
                values = version | {
                    "project": project,
                    "allowed_checks": checks,
                    "source_session": "",
                    "saved_at": int(time.time()),
                }
                created = connection.execute(
                    self._insert(versions)
                    .values(values)
                    .on_conflict_do_nothing(
                        index_elements=[versions.c.project, versions.c.name]
                    )
                    .returning(versions.c.name)
                ).scalar_one_or_none()
                if created is None:
                    existing = _version(connection, project, version["name"])
                    if any(existing[key] != version[key] for key in _PORTABLE_FIELDS):
                        raise Conflict(
                            f"version name is already in use: {version['name']}"
                        )
                    values = dict(existing)
        return values

    def evaluate(
        self, project: str, name: str, fixtures: list[dict], allowed_checks: set[str]
    ) -> dict[str, Any]:
        """Compare a saved version with its recorded parent using planning fixtures."""
        project = label(project, "project")
        name = label(name, "version name or digest")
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
        project = label(project, "project")
        if (
            type(expected_generation) is not int
            or not 1 <= expected_generation < 2**63 - 1
        ):
            raise ValueError("rollback requires a positive expected generation")
        with self._engine.connect() as connection:
            if _head(connection, project)["generation"] != expected_generation:
                raise Conflict("project head changed")
            previous = connection.scalar(
                select(head_events.c.previous_name).where(
                    head_events.c.project == project,
                    head_events.c.generation == expected_generation,
                )
            )
        if previous is None:
            raise NotFound("previous project head is unavailable")
        return self.promote(project, previous, expected_generation)

    def head(self, project: str) -> dict[str, Any]:
        project = label(project, "project")
        with self._engine.connect() as connection:
            return _head(connection, project)

    def promote(
        self, project: str, name: str, expected_generation: int
    ) -> dict[str, Any]:
        project = label(project, "project")
        name = label(name, "version name")
        if (
            type(expected_generation) is not int
            or not 0 <= expected_generation < 2**63 - 1
        ):
            raise ValueError("expected generation must be a nonnegative integer")
        with self._write() as connection:
            if name != BASELINE:
                version = _version(connection, project, name)
                validate_spec(version["spec"], set(version["allowed_checks"]))
                if digest(version["spec"]) != version["digest"]:
                    raise ValueError("saved version digest mismatch")
            if expected_generation == 0:
                connection.execute(
                    self._insert(heads)
                    .values(project=project, name=BASELINE, generation=0)
                    .on_conflict_do_nothing(index_elements=[heads.c.project])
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
                update(heads)
                .where(
                    heads.c.project == project,
                    heads.c.generation == expected_generation,
                )
                .values(name=name, generation=result["generation"])
                .returning(heads.c.generation)
            ).scalar_one_or_none()
            if changed is None:
                raise Conflict("project head changed")
            connection.execute(
                insert(head_events).values(
                    **result,
                    previous_name=previous["name"],
                    changed_at=int(time.time()),
                )
            )
        return result
