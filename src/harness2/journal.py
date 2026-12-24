"""A write-ahead record of model-visible tool exchanges for standalone recovery."""

import json
import time
from uuid import uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    MetaData,
    String,
    Table,
    delete,
    insert,
    select,
    update,
)

from .chat import append_locked
from .schema import Conflict, chats, lock_chat, sessions
from .store import Store

_runs = Table(
    "h2_runs",
    MetaData(),
    Column("id", String(32), primary_key=True),
    Column("session_id", String(255), nullable=False, index=True),
    Column("started", BigInteger, nullable=False),
    Column("seq", BigInteger, nullable=False),
    Column("data", JSON, nullable=False),
)


class Journal:
    """Store the in-flight request before a tool can change the workspace.

    An interrupted call is never replayed by the journal. The next model sees an
    explicit uncertain outcome and must re-inspect state before further work.
    """

    def __init__(self, store: Store, grant: dict):
        self.store = store
        self.sid = grant["session_id"]
        self.generation = grant["runner_generation"]
        _runs.create(store.engine, checkfirst=True)
        self.row = _runs.c.session_id == self.sid
        self.data = self.last() or {}

    def picker(self, project):
        conversations = self.store.chats(project)
        # First-turn cancellations have no completed chat row yet.
        query = (
            select(
                _runs.c.session_id, sessions.c.version, _runs.c.data, _runs.c.started
            )
            .select_from(
                _runs.join(
                    sessions, _runs.c.session_id == sessions.c.session_id
                ).outerjoin(chats, _runs.c.session_id == chats.c.session_id)
            )
            .where(sessions.c.project == project, chats.c.session_id.is_(None))
            .order_by(_runs.c.started.desc())
            .limit(50)
        )
        seen = set()
        with self.store.engine.connect() as db:
            for sid, version, data, started in db.execute(query):
                if sid in seen:
                    continue
                seen.add(sid)
                conversations.append(
                    {
                        "session_id": sid,
                        "version": version,
                        "updated_at": started // 10**9,
                        "count": 0,
                        "title": "Unfinished · "
                        + " ".join(data["prompt"].split())[:80],
                    }
                )
        return sorted(conversations, key=lambda s: s["updated_at"], reverse=True)

    def last(self):
        with self.store.engine.connect() as db:
            return db.scalar(
                select(_runs.c.data)
                .where(self.row)
                .order_by(_runs.c.started.desc())
                .limit(1)
            )

    @property
    def interrupted(self):
        return self.data.get("status") in {"running", "blocked"}

    def start(self, prompt, seq, *, recover=False, workspace=None, planning=False):
        old = self.data
        self.id = uuid4().hex
        self.data = {
            "prompt": prompt,
            "workspace": workspace,
            "planning": planning,
            "pending_hooks": sorted(self.pending_hooks),
            "status": "running",
            "tools": [],
            "usage": {},
            "failures": old.get("failures", {}),
            "steering": [],
        }
        if recover and old.get("prompt") == prompt:
            self.data["tools"] = old.get("tools", [])[-60:]
            self.data["steering"] = old.get("steering", [])
        self._save(
            insert(_runs).values(
                id=self.id, session_id=self.sid, started=time.time_ns(), seq=seq
            )
        )
        return self.messages(self.data)

    @property
    def pending_hooks(self):
        # Older journals only recorded failure counts. Conservatively recheck
        # those IDs on recovery until explicit pending hook data is available.
        return set(self.data.get("pending_hooks", self.data.get("failures", {})))

    def save_hooks(self, names):
        pending = sorted(names)
        if pending != self.data.get("pending_hooks") and hasattr(self, "id"):
            self.data["pending_hooks"] = pending
            self._save()

    def _save(self, stmt=None):
        if stmt is None:
            stmt = update(_runs).where(self.row, _runs.c.id == self.id)
        with self.store.write() as db:
            lock_chat(db, self.sid, self.generation)
            db.execute(stmt.values(data=self.data))

    def before(self, call):
        record = {"call": call, "result": None}
        self.data["tools"].append(record)
        self._save()
        return record

    def after(self, record, result):
        record["result"] = result
        self._save()

    def steer(self, message):
        self.data["steering"].append(message)
        self._save()

    def usage(self, counts, *, update_context=True):
        if update_context and type(counts.get("prompt_tokens")) is int:
            self.data["context_tokens"] = counts["prompt_tokens"]
        for key, value in counts.items():
            if key in {
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
                "cost_usd",
            } and type(value) in (int, float):
                usage = self.data["usage"]
                usage[key] = usage.get(key, 0) + value
        self._save()

    def reset_context(self) -> None:
        """Discard the latest request sample when its context becomes stale."""
        if "context_tokens" not in self.data:
            return
        data = {
            key: value for key, value in self.data.items() if key != "context_tokens"
        }
        with self.store.write() as db:
            lock_chat(db, self.sid, self.generation)
            run_id = getattr(self, "id", None) or db.scalar(
                select(_runs.c.id)
                .where(self.row)
                .order_by(_runs.c.started.desc())
                .limit(1)
            )
            db.execute(
                update(_runs).where(self.row, _runs.c.id == run_id).values(data=data)
            )
        self.data = data

    def checks(self, receipts):
        failures = self.data["failures"]
        for r in receipts:
            name = r["name"]
            if r["ok"]:
                failures.pop(name, None)
            else:
                failures[name] = failures.get(name, 0) + 1
        self._save()

    def finish(self, result):
        data = {**self.data, "status": result["status"]}
        with self.store.write() as db:
            lock_chat(db, self.sid, self.generation)
            stmt = update(_runs).where(self.row, _runs.c.id == self.id)
            if result["status"] == "completed":
                seq = append_locked(db, self.sid, data["prompt"], result["text"])
                stmt = stmt.where(_runs.c.seq == seq)
            if db.execute(stmt.values(data=data)).rowcount != 1:
                raise Conflict("Conversation changed while finishing the task.")
        self.data = data

    @staticmethod
    def messages(data):
        messages = []
        for item in data.get("tools", []):
            call = item["call"]
            result = item["result"] or json.dumps(
                {
                    "error": "Interrupted. Outcome unknown. Inspect current state before retrying."
                }
            )
            messages.extend(
                [
                    {"role": "assistant", "content": None, "tool_calls": [call]},
                    {"role": "tool", "tool_call_id": call["id"], "content": result},
                ]
            )
        messages.extend(
            {"role": "user", "content": text} for text in data.get("steering", [])
        )
        return messages

    def context(self, turns, through):
        with self.store.engine.connect() as db:
            rows = db.execute(
                select(_runs.c.seq, _runs.c.data)
                .where(self.row, _runs.c.seq > through)
                .order_by(_runs.c.started.desc())
                .limit(30)
            )
            by_seq = {}
            for seq, data in rows:
                if data.get("status") == "completed":
                    by_seq.setdefault(seq, data)
        messages = []
        for turn in turns:
            if turn["seq"] > through:
                messages.append({"role": "user", "content": turn["prompt"]})
                messages.extend(self.messages(by_seq.get(turn["seq"], {})))
                messages.append({"role": "assistant", "content": turn["answer"]})
        return messages[-60:]

    def clear(self):
        with self.store.write() as db:
            lock_chat(db, self.sid, self.generation)
            db.execute(delete(_runs).where(self.row))
        self.data = {}
