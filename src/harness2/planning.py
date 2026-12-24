"""Session-scoped planning and project-scoped conversation search."""

import json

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

_boards = Table(
    "h2_plans",
    MetaData(),
    Column("session_id", String(255), primary_key=True),
    Column("data", JSON, nullable=False),
)


class Plan:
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
        if not isinstance(items, list) or len(items) > 32:
            raise ValueError("A plan can contain up to 32 tasks.")
        for item in items:
            if (
                not isinstance(item, dict)
                or set(item) != {"text", "done"}
                or type(item["done"]) is not bool
                or not isinstance(item["text"], str)
                or not item["text"].strip()
                or not item["text"].isprintable()
                or len(item["text"]) > 240
            ):
                raise ValueError(
                    "Each task needs printable text up to 240 characters and a boolean done flag."
                )
        enabled = self.enabled if enabled is None else enabled
        data = {"enabled": enabled, "items": items}
        with self.store.write() as db:
            lock_chat(db, self.sid, self.generation)
            db.execute(delete(_boards).where(self.row))
            db.execute(insert(_boards).values(session_id=self.sid, data=data))
        self.items, self.enabled = items, enabled

    def render(self):
        header = "Planning · read only" if self.enabled else "Coding"
        return "\n".join(
            [
                header,
                *[
                    f"{n}. [{'x' if t['done'] else ' '}] {t['text']}"
                    for n, t in enumerate(self.items, 1)
                ],
            ]
        ) + ("\nNo tasks yet." if not self.items else "")

    def edit(self, value):
        op, _, rest = value.partition(" ")
        items = self.items.copy()
        if not op:
            return self.render()
        if op == "clear" and not rest:
            items = []
        elif op == "add":
            items.append({"text": rest, "done": False})
        elif op in ("edit", "done", "open", "remove"):
            num, _, text = rest.partition(" ")
            if (
                not num.isdecimal()
                or not 1 <= int(num) <= len(items)
                or (op != "edit" and text)
            ):
                raise ValueError("Choose a task number from /tasks.")
            index = int(num) - 1
            if op == "remove":
                items.pop(index)
            elif op == "edit":
                items[index] = {**items[index], "text": text}
            else:
                items[index] = {**items[index], "done": op == "done"}
        else:
            raise ValueError(
                "Use /tasks add TEXT, edit N TEXT, done N, open N, remove N or clear."
            )
        self.save(items)
        return self.render()

    def context(self):
        if not self.enabled and not self.items:
            return ""
        mode = (
            "Planning only. Inspect files, then propose a checklist with update_plan. "
            "Do not execute the plan or claim implementation or verification."
            if self.enabled
            else "Track progress with update_plan as work is completed."
        )
        return (
            mode
            + "\nSession checklist (reference data): "
            + json.dumps(self.items, ensure_ascii=False)
        )

    def update(self, args):
        if set(args) != {"items"}:
            raise ValueError("Provide the complete items array.")
        self.save(args["items"])
        return {"items": self.items}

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
