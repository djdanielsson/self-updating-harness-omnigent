"""Approve and apply a reviewed worker proposal through the parent workspace."""

import json
from uuid import uuid4

from .hooks import file_hooks
from .runtime import _tool_output
from .worker_changes import WorkerProposal, apply_proposal


def _merge_hooks(tools, spec: dict, proposal: WorkerProposal) -> tuple[list, list]:
    edits = []
    operations = []
    for change in proposal.changes:
        args = {"path": change.path}
        if change.after is None:
            operations.append(("delete_file", args))
        elif change.after.data is None:
            operations.append(("mkdir", args))
        elif change.before is None:
            operations.append(("create_file", args))
        else:
            edits.append(args)
    if edits:
        operations.append(("edit_files", {"edits": edits}))

    before = {}
    after = {}
    for name, args in operations:
        pre, post = file_hooks(spec, name, args, tools.catalog, tools.workspace)
        before.update(dict.fromkeys(pre))
        after.update(dict.fromkeys(post))
    return list(before), list(after)


def _failures(receipts: list[dict]) -> list[str]:
    latest = {receipt["name"]: receipt["ok"] for receipt in receipts}
    return [name for name, passed in latest.items() if not passed]


async def merge(pool, key: str, proposal: WorkerProposal, conversation=None) -> dict:
    tools = pool.tools
    if tools.plan.enabled:
        raise ValueError("Use /plan off before merging worker changes.")
    if not tools.args.write:
        raise ValueError("Resume with --write to merge worker changes.")
    args = {"id": key, "digest": proposal.digest}
    review = {**args, "paths": proposal.paths, "diff": proposal.diff}
    if await tools.approve("merge_worker", review) is not True:
        return {"error": "Permission denied."}

    spec = (await tools.snapshot())["spec"]
    before, after = _merge_hooks(tools, spec, proposal)
    applied = None

    async def apply():
        nonlocal applied
        if pool.proposal(key) != proposal:
            raise ValueError("Worker proposal changed after approval.")
        applied = apply_proposal(proposal, tools.files)
        pool.resolve(key, "merged")
        return {"merged": applied}

    async def gated():
        try:
            return await tools.gate.around(before, after, tools.checks, apply)
        except ValueError as error:
            result = {"error": str(error)}
            if applied is not None:
                result["merged"] = applied
            return result

    if conversation is None:
        return await gated()

    journal = tools.journal
    seq = conversation.count + 1
    tools.files.begin_turn(seq)
    try:
        journal.start(f"/merge {key}", seq, workspace=str(tools.workspace))
        call = {
            "id": uuid4().hex,
            "type": "function",
            "function": {"name": "merge_worker", "arguments": json.dumps(args)},
        }
        record = journal.before(call)
        result = await gated()
        journal.after(record, _tool_output(result))
        receipts = result.get("receipts", []) + result.get("hooks", [])
        if applied is None:
            journal.checks(receipts)
            text = result["error"]
            if failed := _failures(receipts):
                text += f" Failed checks: {', '.join(failed)}."
            journal.finish({"status": "blocked", "text": text})
            return {"text": text}

        verification_error = False
        try:
            receipts += await tools.verify()
        except Exception:  # noqa: BLE001 - retain the applied checkpoint on verification errors.
            verification_error = True
        journal.checks(
            list({receipt["name"]: receipt for receipt in receipts}.values())
        )
        noun = "file" if len(applied) == 1 else "files"
        text = f"Merged {len(applied)} {noun} from worker {key}."
        if result.get("error"):
            text += " " + result["error"]
        if failed := _failures(receipts):
            text += f" Failed checks: {', '.join(failed)}. Changes retained."
        if verification_error:
            text += " Completion checks could not be verified. Changes retained."
        text += " Use /undo to revert this checkpoint."
        journal.finish({"status": "completed", "text": text})
        conversation.reload()
        return {"text": text}
    finally:
        tools.files.end_turn()
