"""Explicit Harness² tool commands shared by Chat and its terminal."""

import json

AGENT_COMMANDS = {
    "/todo": "[add TEXT | start N | done N | open N | edit N TEXT | remove N]",
    "/tasks": "Show or edit the shared checklist",
    "/tools": "List tools available to this turn",
    "/harness": "Inspect the current harness draft",
    "/diff": "Compare the draft with the pinned harness",
    "/checks": "Run applicable approved checks",
    "/skill": "ID   Read saved guidance",
    "/workflow": "ID   Run an approved workflow",
}


def todo_args(value):
    op, _, rest = value.partition(" ")
    rest = rest.strip()
    if not op or value == "list":
        return {"action": "list"}
    if op == "add" and rest:
        return {"action": op, "text": rest}
    number, _, text = rest.partition(" ")
    if number.isdecimal() and len(number) <= 2:
        if op == "edit" and text.strip():
            return {"action": op, "item": int(number), "text": text.strip()}
        if op in {"start", "done", "open", "remove"} and not text:
            return {"action": op, "item": int(number)}
    raise ValueError("Usage  /todo " + AGENT_COMMANDS["/todo"])


async def command_result(prompt, tools):
    """Return None for normal turns. Commands never dispatch arbitrary tool names."""
    words = prompt.strip().split(maxsplit=1)
    if not words or words[0] not in AGENT_COMMANDS:
        return None
    name, value = words[0], words[1] if len(words) > 1 else ""
    if name == "/tools":
        return "Tools\n" + "\n".join(
            sorted(t["function"]["name"] for t in tools.schemas())
        )
    if name in {"/todo", "/tasks"}:
        try:
            args = todo_args(value)
        except ValueError as exc:
            return str(exc)
        result = await tools.call("todo", args)
        if "items" in result and isinstance(result["items"], list):
            lines = [f"Todo {result.get('completed', 0)}/{result.get('total', 0)}"]
            for row in result["items"]:
                if isinstance(row, dict):
                    lines.append(
                        f"{row.get('item')}. {row.get('status')}  {row.get('text')}"
                    )
            return "\n".join(lines)
    elif name in {"/skill", "/workflow"}:
        if not value:
            return "Usage  " + name + " " + AGENT_COMMANDS[name]
        result = await tools.call(
            "use_skill" if name == "/skill" else "run_workflow", {"id": value}
        )
    elif name == "/checks":
        result = await tools.call("run_checks", {})
    else:
        result = await tools.call("inspect", {})
        if name == "/diff" and {"base_spec", "spec"} <= result.keys():
            from .cli import draft_diff

            return draft_diff(result)[:16000] or "No changes to the pinned harness."
    return json.dumps(result, indent=2, ensure_ascii=False)[:16000]
