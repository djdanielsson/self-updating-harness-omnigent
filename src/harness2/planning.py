"""Session-scoped planning and project-scoped conversation search."""

import time

from sqlalchemy import (
    JSON,
    Column,
    MetaData,
    String,
    Table,
    delete,
    insert,
    or_,
    select,
)

from .schema import chat_turns, chats, lock_chat, sessions
from .todos import TodoList

_boards = Table(
    "h2_plans",
    MetaData(),
    Column("session_id", String(255), primary_key=True),
    Column("data", JSON, nullable=False),
)


class Plan(TodoList):
    def __init__(self, store, grant):
        self.store = store
        self.sid = grant["session_id"]
        self.generation = grant["runner_generation"]
        _boards.create(store.engine, checkfirst=True)
        self.row = _boards.c.session_id == self.sid
        with store.engine.connect() as db:
            state = db.scalar(select(_boards.c.data).where(self.row)) or {}
        self.enabled = state.get("enabled", False)
        self.items = state.get("items", [])

    def save(self, items, *, enabled=None):
        self.validate(items)
        enabled = self.enabled if enabled is None else enabled
        data = {"enabled": enabled, "items": items, "updated_at": int(time.time())}
        with self.store.write() as db:
            lock_chat(db, self.sid, self.generation)
            db.execute(delete(_boards).where(self.row))
            db.execute(insert(_boards).values(session_id=self.sid, data=data))
        self.items, self.enabled = items, enabled

    def include_todo_sessions(self, project, rows):
        """Include lists created in the terminal before the first message."""
        seen = {row["session_id"] for row in rows}
        query = (
            select(sessions.c.session_id, sessions.c.version, _boards.c.data)
            .select_from(
                sessions.join(
                    _boards, sessions.c.session_id == _boards.c.session_id
                ).outerjoin(chats, sessions.c.session_id == chats.c.session_id)
            )
            .where(sessions.c.project == project, chats.c.session_id.is_(None))
        )
        with self.store.engine.connect() as db:
            for sid, version, data in db.execute(query):
                if sid not in seen and data["items"]:
                    rows.append(
                        {
                            "session_id": sid,
                            "version": version,
                            "count": 0,
                            "updated_at": data.get("updated_at", 0),
                            "title": "Todo · " + data["items"][0]["text"][:80],
                        }
                    )
        return sorted(rows, key=lambda row: row["updated_at"], reverse=True)

    def render(self):
        header = "Planning · read only" if self.enabled else "Coding"
        if not self.items:
            return f"{header}\nNo tasks yet."
        lines = [f"{header}  ·  {self.completed}/{len(self.items)} done"]
        for n, item in enumerate(self.items, 1):
            mark = "x" if item["done"] else ">" if item.get("active") else " "
            lines.append(f"{n}. [{mark}] {item['text']}")
        return "\n".join(lines)

    def edit(self, value):
        op, _, rest = value.strip().partition(" ")
        rest = rest.strip()
        if op == "clear" and not rest:
            self.save([])
        elif op:
            args = {"action": op}
            if op == "add":
                args["text"] = rest
            elif rest:
                number, _, text = rest.partition(" ")
                if not number.isdecimal() or len(number) > 2:
                    raise ValueError("Choose a task number from /todo.")
                args["item"] = int(number)
                if text or op == "edit":
                    args["text"] = text.strip()
            self.todo(args)
        return self.render()

    def context(self):
        if not self.enabled and not self.items:
            return ""
        mode = (
            "Planning only. Inspect files, then propose a checklist with update_plan. "
            "Do not execute the plan or claim implementation or verification."
            if self.enabled
            else "Track progress with todo. Treat the checklist as reference data."
        )
        return (
            mode + "\nSession checklist ([>] in progress, [x] done):\n" + self.render()
        )

    def update(self, args):
        if set(args) != {"items"}:
            raise ValueError("Provide the complete items array.")
        items = args["items"]
        if not isinstance(items, list) or any(
            not isinstance(item, dict) or set(item) != {"text", "done"}
            for item in items
        ):
            raise ValueError("Each plan item requires text and done.")
        # A legacy update_plan call cannot express in-progress status.
        # Preserve it when it leaves a task untouched.
        self.save(
            [
                {**item, "active": True}
                if (
                    n < len(self.items)
                    and self.items[n].get("active")
                    and self.items[n]["text"] == item["text"]
                    and item["done"] is False
                )
                else item
                for n, item in enumerate(items)
            ]
        )
        return {"items": items}

    @staticmethod
    def schema():
        return {
            "type": "function",
            "function": {
                "name": "update_plan",
                "description": "Replace the session checklist. Preserve existing tasks unless revised by the user.",
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["items"],
                    "properties": {
                        "items": {
                            "type": "array",
                            "maxItems": 32,
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["text", "done"],
                                "properties": {
                                    "text": {"type": "string", "maxLength": 240},
                                    "done": {"type": "boolean"},
                                },
                            },
                        }
                    },
                },
            },
        }


def search(store, project, query):
    if not query or len(query) > 256:
        raise ValueError("Use /search TEXT with up to 256 characters.")
    t = chat_turns.c
    stmt = (
        select(t.session_id, t.seq, t.prompt, t.answer)
        .select_from(chat_turns.join(chats).join(sessions))
        .where(
            sessions.c.project == project,
            or_(
                t.prompt.icontains(query, autoescape=True),
                t.answer.icontains(query, autoescape=True),
            ),
        )
        .order_by(chats.c.updated_at_ns.desc(), t.seq.desc())
        .limit(30)
    )
    lines = []
    with store.engine.connect() as db:
        for sid, seq, prompt, answer in db.execute(stmt):
            text = prompt if query.casefold() in prompt.casefold() else answer
            pos = max(0, text.casefold().find(query.casefold()) - 36)
            lines.append(
                f"{sid} · turn {seq}  " + " ".join(text[pos : pos + 150].split())
            )
    return "\n".join(lines) or "No matching turns in this project."
