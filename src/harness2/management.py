"""Owner-only terminal commands for inspecting and publishing harness branches."""

import json
import shlex
from pathlib import Path
from uuid import uuid4

from .config import unique_properties


async def manage(app, command):
    sub, _, rest = command.partition(" ")
    sub = sub or "session"
    if sub in {"session", "diff", "save", "promote", "versions"}:
        return await app.command("/" + sub, rest)
    store = app.store
    project = app.project
    checks = set(app.catalog)
    sid = app.snapshot["session_id"]
    if sub == "history":
        data = store.history(project)
        data["draft"] = store.draft_history(sid)
    elif sub == "rollback":
        app.head = store.rollback(project, app.head["generation"])
        app.line(f"Restored project default {app.head['name']}. Current pin unchanged.")
        return
    elif sub == "revert":
        await app.tools.call("revert", {"expected_digest": app.snapshot["digest"]})
        app.snapshot = await app.tools.snapshot()
        app.line("Reverted the last harness change.")
        return
    elif sub == "fork" and rest:
        return await app.command("/new", rest)
    elif sub == "freeze":
        return await app.branch(rest or uuid4().hex, frozen=True)
    elif sub in {"export", "import", "evaluate"}:
        args = shlex.split(rest)
        if len(args) != 2:
            raise ValueError(f"Usage  /harness {sub} VERSION FILE")
        name, location = args
        path = Path(location).expanduser()
        if sub == "export":
            data = store.export_version(project, name, checks)
            with path.open("x", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
            app.line(f"Exported {name} to {path}.")
            return
        if not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
            raise ValueError("Choose a JSON file under 4 MiB.")
        data = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=unique_properties
        )
        if sub == "import":
            store.import_version(project, name, data, checks)
            app.line(f"Imported {name}. Use /new {name} to inspect it.")
            return
        data = store.evaluate(project, name, data, checks)
    else:
        app.line(
            "/harness  session · diff · save NAME · promote NAME · versions · history\n"
            "fork VERSION · freeze [ID] · revert · rollback · export/import/evaluate VERSION FILE"
        )
        return
    app.line(json.dumps(data, indent=2, ensure_ascii=False))
