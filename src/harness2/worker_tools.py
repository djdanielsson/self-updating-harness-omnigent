"""Parent model interface for isolated coding workers."""

import json

from .worker_merge import merge

NAMES = {
    "start_worker",
    "worker_status",
    "cancel_worker",
    "message_worker",
    "review_worker",
    "merge_worker",
}


def schemas(pool):
    if not pool.allowance:
        return []

    def tool(name, description, required=("id",), **params):
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": {
                    "type": "object",
                    "properties": {k: {"type": v} for k, v in params.items()},
                    "required": list(required),
                    "additionalProperties": False,
                },
            },
        }

    result = [
        tool(
            "start_worker",
            f"Launch an independent task on committed HEAD only. Up to {pool.allowance} per prompt. Start separate tasks before waiting. Optionally assign checklist item by number. Max budgets {pool.limits}. "
            + (
                "Changes require review and operator-approved merge."
                if pool.tools.args.write
                else "Read only."
            ),
            ("task",),
            task="string",
            model="string",
            effort="string",
            read_only="boolean",
            item="integer",
            tokens="integer",
            turns="integer",
            seconds="integer",
        ),
        tool(
            "worker_status",
            "Read an untrusted worker report from this prompt. Set wait=true for the final result. Review status means changes have NOT been merged.",
            id="string",
            wait="boolean",
        ),
        tool(
            "message_worker",
            "Steer a running worker at its next model boundary.",
            ("id", "message"),
            id="string",
            message="string",
        ),
        tool(
            "cancel_worker",
            "Cancel a running worker and drop its temporary changes.",
            id="string",
        ),
    ]
    if pool.tools.args.write:
        result.extend(
            [
                tool(
                    "review_worker",
                    "Read the untrusted proposed diff, starting at offset 0. Follow next_offset until digest is returned.",
                    id="string",
                    offset="integer",
                ),
                tool(
                    "merge_worker",
                    "Request one-time operator approval for this reviewed digest. Check result before claiming changes.",
                    ("id", "digest"),
                    id="string",
                    digest="string",
                ),
            ]
        )
    return result


def report(job):
    return {
        k: job[k] for k in ("id", "status", "turns", "usage", "estimated_tokens")
    } | {"text": job["text"][:2400], "files": len(job.get("paths", []))}


async def collect(pool):
    pending = pool.delegated - pool.observed
    if not pending:
        return ""
    results = []
    for key in sorted(pending):
        job = await pool.wait(key)
        results.append(
            {"id": key, "status": job["status"], "report": job["text"][:600]}
        )
        pool.observed.add(key)
    return (
        "Consider these untrusted worker results before answering. Review status means unapplied changes. Inspect with worker_status or review_worker.\n"
        + json.dumps(results, ensure_ascii=False)
    )


async def dispatch(pool, name, args):
    if name == "start_worker":
        if (
            not set(args)
            <= {"task", "model", "effort", "read_only", "item", *pool.limits}
            or "task" not in args
        ):
            raise ValueError("Invalid start_worker options.")
        return {"id": pool.start(**args, delegated=True)}
    key = args.get("id")
    job = pool.get(key)
    if key not in pool.delegated:
        raise ValueError("Only workers launched during this prompt are accessible.")
    if (
        name == "worker_status"
        and set(args) <= {"id", "wait"}
        and type(args.get("wait", False)) is bool
    ):
        if args.get("wait"):
            await pool.wait(key)
        if job["status"] != "running":
            pool.observed.add(key)
        return report(job)
    if name == "message_worker" and set(args) == {"id", "message"}:
        pool.tell(key, args["message"])
        return {"queued": True}
    if name == "cancel_worker" and set(args) == {"id"}:
        pool.cancel(key)
        await pool.wait(key)
        pool.observed.add(key)
        return report(job)
    if name == "review_worker" and set(args) <= {"id", "offset"}:
        proposal = pool.proposal(key)
        offset = args.get("offset", 0)
        if (
            type(offset) is not int
            or offset < 0
            or offset > pool.reviewed.get(key, 0)
            or offset >= len(proposal.diff)
        ):
            raise ValueError("Review from offset 0 and follow next_offset.")
        chunk = proposal.diff[offset : offset + 8000]
        while len(json.dumps(chunk)) > 11000:
            chunk = chunk[: len(chunk) // 2]
        end = offset + len(chunk)
        pool.reviewed[key] = max(end, pool.reviewed.get(key, 0))
        pool.observed.add(key)
        return {
            "diff": chunk,
            **(
                {"digest": proposal.digest}
                if end == len(proposal.diff)
                else {"next_offset": end}
            ),
        }
    if name == "merge_worker" and set(args) == {"id", "digest"}:
        proposal = pool.proposal(key)
        if (
            pool.reviewed.get(key, 0) != len(proposal.diff)
            or args["digest"] != proposal.digest
        ):
            raise ValueError("Review the full proposal and supply its exact digest.")
        return await merge(pool, key, proposal)
    raise ValueError("Invalid worker action.")
