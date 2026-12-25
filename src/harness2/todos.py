"""Numbered session todos shared by planning, coding and the operator."""

import json

from .runtime import MAX_TOOL_OUTPUT_BYTES

_ACTIONS = ("list", "add", "start", "done", "open", "edit", "remove")
_LIMIT = 32
_MAX_TEXT = 240


def todo_schema():
    text = {"type": "string", "minLength": 1, "maxLength": _MAX_TEXT}
    return {
        "type": "function",
        "function": {
            "name": "todo",
            "description": (
                "Track multi-step work in the shared session checklist. List first to see current numbers. "
                "Add with text for one task or texts for a batch. Start, done, open (reopen), or remove by item number. "
                "Edit with item and text. Numbers shift after removal. "
                "Mark done only after completing the work. If next_item is returned, list from that item."
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["action"],
                "properties": {
                    "action": {"type": "string", "enum": list(_ACTIONS)},
                    "item": {"type": "integer", "minimum": 1, "maximum": _LIMIT},
                    "text": text,
                    "texts": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": _LIMIT,
                        "items": text,
                    },
                },
            },
        },
    }


def _status(item):
    if item["done"]:
        return "completed"
    return "in_progress" if item.get("active") else "pending"


class TodoList:
    """Keep the original text/done format for pending and completed plan items."""

    def __init__(self):
        self.items = []

    def save(self, items):
        self.validate(items)
        self.items = items

    @staticmethod
    def validate(items):
        if not isinstance(items, list) or len(items) > _LIMIT:
            raise ValueError(f"A plan can contain up to {_LIMIT} tasks.")
        for item in items:
            if (
                not isinstance(item, dict)
                or set(item) - {"text", "done", "active"}
                or type(item.get("done")) is not bool
                or ("active" in item and (item["active"] is not True or item["done"]))
                or not isinstance(item.get("text"), str)
                or not item["text"].strip()
                or not item["text"].isprintable()
                or len(item["text"]) > _MAX_TEXT
            ):
                raise ValueError(
                    f"Use printable task text up to {_MAX_TEXT} characters and a boolean done flag."
                )

    @property
    def completed(self):
        return sum(item["done"] for item in self.items)

    def progress(self):
        if not self.items:
            return ""
        count = f"Todo {self.completed}/{len(self.items)}"
        for active, label in ((True, "Doing"), (False, "Next")):
            for n, item in enumerate(self.items, 1):
                if not item["done"] and bool(item.get("active")) == active:
                    return f"{count}  ·  {label} {n}  {item['text']}"
        return f"{count}  ·  All done"

    def snapshot(self, start=1, *, bounded=True):
        # Escape cost varies with Unicode. Keep each page valid JSON even when
        # every task contains characters that serialize as surrogate pairs.
        result = {"total": len(self.items), "completed": self.completed, "items": []}
        remaining = MAX_TOOL_OUTPUT_BYTES - 128
        for n, item in enumerate(self.items[start - 1 :], start):
            row = {"item": n, "text": item["text"], "status": _status(item)}
            remaining -= len(json.dumps(row)) + 2
            if bounded and remaining < 0:
                result["next_item"] = n
                break
            result["items"].append(row)
        return result

    def todo(self, args):
        action = args.get("action")
        if action not in _ACTIONS:
            raise ValueError("Choose a todo action from " + ", ".join(_ACTIONS) + ".")
        required = {"action"}
        if action in ("add", "edit"):
            required.add("texts" if action == "add" and "texts" in args else "text")
        if action not in ("list", "add") or (action == "list" and "item" in args):
            required.add("item")
        if set(args) != required:
            raise ValueError(
                f"Todo {action} requires only " + ", ".join(sorted(required)) + "."
            )
        num = args.get("item")
        if "item" in args and (type(num) is not int or not 1 <= num <= len(self.items)):
            raise ValueError(
                "Choose an existing todo number. Use list for current numbers."
            )
        if action == "list":
            return self.snapshot(num or 1)

        items = self.items.copy()
        if action == "add":
            texts = args["texts"] if "texts" in args else [args["text"]]
            if not isinstance(texts, list) or not 1 <= len(texts) <= _LIMIT:
                raise ValueError(f"Provide a list of 1 to {_LIMIT} tasks.")
            items.extend({"text": text, "done": False} for text in texts)
        elif action == "remove":
            items.pop(num - 1)
        elif action == "edit":
            items[num - 1] = {**items[num - 1], "text": args["text"]}
        else:
            item = {"text": items[num - 1]["text"], "done": action == "done"}
            if action == "start":
                item["active"] = True
            items[num - 1] = item
        self.save(items)
        result = self.snapshot()
        changed = len(items) if action == "add" else num
        if action != "remove" and changed >= result.get("next_item", _LIMIT + 1):
            return self.snapshot(changed)
        return result
