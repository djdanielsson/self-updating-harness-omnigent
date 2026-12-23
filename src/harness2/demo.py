"""Deterministic offline test of adaptation, repair and project isolation."""

import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from sqlalchemy.engine import URL

from .engine import baseline, digest
from .sessions import LocalSession
from .standalone import describe_event
from .store import Store

_INVALID = '{"amount_minor": "2500"}'
_VALID = '{"amount_minor": 2500}'
_CHECK = "invoice.contract"


def _tool(name: str, **arguments) -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "type": "function",
                "id": "demo_" + name,
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
    }


async def _script(messages: list[dict], tools: list[dict]) -> dict:
    """Provide only model replies. All dispatch, checks and writes use the real runtime."""
    del tools
    turns = sum(message["role"] == "assistant" for message in messages)
    if turns == 0:
        return _tool(
            "propose_patch",
            patch={
                "schema": 1,
                "base": digest(baseline()),
                "policy": {"guidance": "Keep invoice amounts in integer minor units."},
                "add_rules": [
                    {
                        "id": "invoice-amount",
                        "when": {"changed_paths": ["invoice.json"]},
                        "before": "finish",
                        "actions": [{"check": _CHECK}],
                        "on_failure": {
                            "return_to": "repair",
                            "max_retries": 1,
                            "exhausted": "report_blocked",
                        },
                    }
                ],
            },
        )
    if turns == 1:
        return {"role": "assistant", "content": "The invoice is ready."}
    if turns == 2:
        return _tool("read_file", path="invoice.json")
    if turns == 3:
        data = json.loads(messages[-1]["content"])
        read = data.get("result", data)
        return _tool(
            "edit_file",
            path="invoice.json",
            expected_digest=read["digest"],
            old=_INVALID,
            new=_VALID,
        )
    return {"role": "assistant", "content": "Repaired the invoice amount."}


async def demonstrate(write=print) -> None:
    from .runtime import run_agent
    from .workspace import WorkspaceTools

    write("Harness² offline demo · scripted model replies · real file edits and checks")
    with tempfile.TemporaryDirectory(prefix="harness2-") as directory:
        root = Path(directory)
        workspace = root / "app"
        await asyncio.to_thread(
            subprocess.run,
            ["git", "init", "--quiet", workspace],
            check=True,
            timeout=10,
        )
        invoice = workspace / "invoice.json"
        invoice.write_text(_INVALID, encoding="utf-8")
        catalog = {
            _CHECK: [
                sys.executable,
                "-I",
                "-c",
                (
                    "import json, pathlib; data=json.loads(pathlib.Path('invoice.json').read_text()); "
                    "raise SystemExit(type(data['amount_minor']) is not int)"
                ),
            ]
        }
        checks = []

        async def report(event):
            if event["type"] == "checks":
                checks.extend(row["ok"] for row in event["receipts"])
            if line := describe_event(event):
                write("  " + line)

        store = Store(str(URL.create("sqlite", database=str(root / "demo.db"))))
        try:

            def start(name: str, mode: str) -> WorkspaceTools:
                grant = store.new("billing", name, list(catalog), mode=mode)
                return WorkspaceTools(
                    workspace=workspace,
                    catalog=catalog,
                    session=LocalSession(store, grant),
                    allow_write=name == "learn",
                )

            write(
                "1. Learn a rule. The starting invoice contains a string instead of an integer."
            )
            learn = start("learn", "clean")
            result = await run_agent(
                model=_script,
                tools=learn,
                prompt="Check and repair the invoice.",
                on_event=report,
            )
            if (
                result["status"] != "completed"
                or checks != [False, True]
                or invoice.read_text(encoding="utf-8") != _VALID
            ):
                raise RuntimeError(
                    "Demo failed to verify the repair: " + result["text"]
                )
            write("2. Save the verified draft and promote it in a disposable database.")
            store.save("learn", "invoice-v1", (await learn.snapshot())["digest"])
            store.promote("billing", "invoice-v1", 0)
            invoice.write_text('{"amount_minor": 1375}', encoding="utf-8")
            project = start("next", "project")
            clean = start("control", "clean")
            inherited = await project.verify()
            fresh = await clean.verify()
            if len(inherited) != 1 or not inherited[0]["ok"] or fresh:
                raise RuntimeError("Demo failed to isolate clean and project versions")
            write("3. New Project session → invoice-v1 · 1 check passed")
            write("   New Clean session   → baseline   · 0 checks")
        finally:
            store.close()
    write("PASS · Temporary workspace and database removed.")
