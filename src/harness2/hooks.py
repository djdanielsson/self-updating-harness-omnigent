"""Shared file-operation hook planning and recoverable completion obligations."""

from pathlib import Path

from . import engine


def file_hooks(spec, name, args, catalog, workspace):
    """Match the actual target paths, including both sides of a move or each batch edit."""
    if not spec.get("hooks") or name not in engine.HOOK_TOOLS:
        return [], []
    if name == "edit_files":
        targets = [item["path"] for item in args["edits"]]
    else:
        targets = [args.get("path", args.get("file_path", "."))]
        if name == "move_file":
            targets.append(args["destination"])
    paths = []
    for target in targets:
        if target == ".":
            continue
        path = Path(target)
        if path.is_absolute():
            path = path.relative_to(workspace)
        paths.append(path.as_posix())

    def plan(phase):
        checks = engine.hook_plan(spec, name, phase, paths, set(catalog))
        if name == "edit_files":
            checks.extend(
                engine.hook_plan(spec, "edit_file", phase, paths, set(catalog))
            )
        return list(dict.fromkeys(checks))

    return plan("before"), plan("after")


class HookGate:
    """Arm before dispatch, clearing an obligation only on a verified pass."""

    def __init__(self, pending=(), save=None):
        self.pending = set(pending)
        self.save = save

    def arm(self, names):
        self.pending.update(names)
        if self.save:
            self.save(self.pending)

    def verified(self, receipts):
        self.pending.difference_update(r["name"] for r in receipts if r["ok"])
        if self.save:
            self.save(self.pending)

    async def around(self, before, after, run, action):
        self.arm(before)
        pre = await run(before) if before else []
        self.verified(pre)
        if any(not r["ok"] for r in pre):
            return {"error": "Before-hook blocked this action.", "receipts": pre}
        self.arm(after)
        result = await action()
        post = await run(after) if after else []
        self.verified(post)
        if pre or post:
            result["hooks"] = pre + post
        return result

    async def verify(self, receipts, run):
        remaining = sorted(self.pending - {r["name"] for r in receipts})
        if remaining:
            receipts.extend({**r, "max_retries": 1} for r in await run(remaining))
        self.verified(receipts)
        if self.pending - {r["name"] for r in receipts}:
            raise ValueError("Missing required hook results.")
        return receipts
