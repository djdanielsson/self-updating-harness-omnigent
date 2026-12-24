"""Terminal controls for parallel work and operator review."""

from .worker_merge import merge
from .worker_pool import label

LIVE = {"/workers", "/tell", "/cancel"}
COMMANDS = {
    "/worker": "[--read-only] [--model ID] [--effort LEVEL] [--item N] [--tokens N] [--turns N] [--seconds N] TASK",
    "/workers": "[ID]   List workers or inspect a report",
    "/tell": "ID MESSAGE   Steer a worker",
    "/cancel": "ID   Stop a worker",
    "/review": "ID   Show the proposed diff",
    "/merge": "ID   Review and apply a proposal with approval",
    "/discard": "ID   Delete a worker report and its pending proposal",
}


def parse(value):
    # Only parse leading flags. Keep source snippets, quotes and newlines intact.
    options = {}
    while value.startswith("--"):
        flag, _, value = value.partition(" ")
        value = value.lstrip()
        if flag == "--":
            break
        if flag == "--read-only":
            options["read_only"] = True
            continue
        key = flag[2:]
        arg, _, value = value.partition(" ")
        value = value.lstrip()
        if key in {"model", "effort"} and arg:
            options[key] = arg
        elif key in {"tokens", "turns", "seconds", "item"} and arg.isdecimal():
            options[key] = int(arg)
        else:
            raise ValueError("Usage  /worker " + COMMANDS["/worker"])
    return {"task": value, **options}


def live(app, name, value):
    pool = app.tools.workers
    if name == "/workers":
        if value:
            job = pool.get(value)
            mode = "isolated edits" if job["write"] else "read only"
            app.line(
                label(job)
                + f"\n{mode} · {job['limits']['seconds']}s limit\n"
                + job["task"]
                + "\n"
                + job["text"]
            )
        else:
            app.line(
                "\n".join(map(label, pool.jobs.values()))
                or "No workers. Use /worker TASK to start one."
            )
    elif name == "/tell":
        key, _, message = value.partition(" ")
        pool.tell(key, message)
        app.line(f"Queued message for worker {key}.")
    else:
        pool.cancel(value)
        app.line(f"Stopping worker {value}.")


async def command(app, name, value):
    pool = app.tools.workers
    if name in LIVE:
        live(app, name, value)
    elif name == "/worker":
        pool.start(**parse(value))
    elif name == "/discard":
        if pool.get(value)["status"] == "review" and not await app.approve(
            "discard_worker", {"id": value, "effect": "Delete unapplied proposal"}
        ):
            app.line("Kept proposal.")
            return
        pool.discard(value)
        app.line(f"Discarded worker {value}.")
    elif name == "/review":
        proposal = pool.proposal(value)
        app.line(label(pool.get(value)) + "\n" + pool.get(value)["text"])
        app.show_diff(proposal.diff)
        app.line(f"Digest  {proposal.digest}\n/merge {value}  ·  /discard {value}")
    else:
        result = await merge(pool, value, pool.proposal(value), app.conversation)
        app.line(result.get("text") or result.get("error") or str(result))
