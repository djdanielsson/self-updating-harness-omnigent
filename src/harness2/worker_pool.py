"""Session-owned, isolated background workers and durable review proposals."""

import asyncio
import os
import time
from collections import deque
from uuid import uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    MetaData,
    String,
    Table,
    delete,
    insert,
    select,
)
from sqlalchemy.exc import SQLAlchemyError

from .models import is_model_allowed, thinking_levels
from .provider import ChatModel
from .provider_protocols import valid_model_id
from .schema import chats, lock_chat, sessions
from .worker_changes import WorkerCheckout, deserialize_proposal, serialize_proposal
from .worker_runner import run_worker

_jobs = Table(
    "h2_workers",
    MetaData(),
    Column("session_id", String(255), primary_key=True),
    Column("id", String(12), primary_key=True),
    Column("started", BigInteger, nullable=False),
    Column("data", JSON, nullable=False),
    Column("proposal", JSON),
)


def label(job):
    task = " ".join(job["task"].split())[:72]
    usage = job["usage"]
    count = usage.get(
        "total_tokens",
        usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0),
    )
    tokens = (
        "~" if job["estimated_tokens"] else ""
    ) + f"{count + job['estimated_tokens']:,}"
    state = job["status"]
    if state == "running":
        state = job["activity"]
    elif state == "review":
        count_files = len(job["paths"])
        noun = "file" if count_files == 1 else "files"
        state = f"review · {count_files} {noun} · /review {job['id']}"
    elif state == "blocked":
        state += " · " + " ".join(job["text"].split())[:140]
    model = job["model"] + (f" ({job['effort']})" if job["effort"] else "")
    return f"{job['id']}  {state}  ·  {model}  ·  {job['turns']}/{job['limits']['turns']} turns  ·  {tokens}/{job['limits']['tokens']:,} tokens\n  {task}"


def _message(text):
    if (
        not isinstance(text, str)
        or not text.strip()
        or len(text.encode()) > 8192
        or "\x00" in text
    ):
        raise ValueError("Provide a task or message of up to 8192 bytes.")
    return text.strip()


async def _blocking(fn, *args, cleanup=None):
    # A cancelled await doesn't stop its thread. Never remove a checkout
    # while a Git operation or diff is still using it.
    pending = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        result = await pending
        if cleanup:
            await asyncio.to_thread(cleanup, result)
        raise


class WorkerPool:
    def __init__(self, tools):
        self.tools = tools
        self.journal = tools.journal
        self.store = self.journal.store
        self.row = _jobs.c.session_id == self.journal.sid
        self.allowance = getattr(tools.args, "workers", 0)
        self.limits = {
            name: getattr(tools.args, "worker_" + name, limit)
            for name, limit in (("tokens", 64000), ("turns", 12), ("seconds", 300))
        }
        self.jobs = {}
        self.running = {}
        self.inbox = {}
        self.delegated = set()
        self.observed = set()
        self.reviewed = {}
        self.notify = self.factory = self.provider = None
        _jobs.create(self.store.engine, checkfirst=True)
        with self.store.engine.connect() as db:
            for job in db.scalars(
                select(_jobs.c.data).where(self.row).order_by(_jobs.c.started)
            ):
                if job["status"] == "running":
                    job.update(
                        status="interrupted",
                        text="The previous session ended before this worker finished.",
                    )
                self.jobs[job["id"]] = job

    def picker(self, project):
        """Include standalone worker tasks before the first conversation turn."""
        rows = self.journal.picker(project)
        seen = {row["session_id"] for row in rows}
        query = (
            select(
                _jobs.c.session_id, sessions.c.version, _jobs.c.started, _jobs.c.data
            )
            .select_from(
                _jobs.join(
                    sessions, _jobs.c.session_id == sessions.c.session_id
                ).outerjoin(chats, _jobs.c.session_id == chats.c.session_id)
            )
            .where(sessions.c.project == project, chats.c.session_id.is_(None))
            .order_by(_jobs.c.started.desc())
            .limit(100)
        )
        with self.store.engine.connect() as db:
            for sid, version, started, data in db.execute(query):
                if sid not in seen:
                    seen.add(sid)
                    rows.append(
                        {
                            "session_id": sid,
                            "version": version,
                            "updated_at": started // 10**9,
                            "count": 0,
                            "title": "Worker · " + " ".join(data["task"].split())[:80],
                        }
                    )
        return sorted(rows, key=lambda row: row["updated_at"], reverse=True)

    def _save(self, job, proposal=None):
        with self.store.write() as db:
            lock_chat(db, self.journal.sid, self.journal.generation)
            db.execute(delete(_jobs).where(self.row, _jobs.c.id == job["id"]))
            db.execute(
                insert(_jobs).values(
                    session_id=self.journal.sid,
                    id=job["id"],
                    started=job["started"],
                    data=job,
                    proposal=serialize_proposal(proposal) if proposal else None,
                )
            )

    def clear(self):
        if self.running:
            raise ValueError("Stop running workers first.")
        with self.store.write() as db:
            lock_chat(db, self.journal.sid, self.journal.generation)
            db.execute(delete(_jobs).where(self.row))
        self.jobs.clear()

    def get(self, key):
        if not isinstance(key, str) or key not in self.jobs:
            raise ValueError("Choose an ID from /workers.")
        return self.jobs[key]

    def proposal(self, key):
        job = self.get(key)
        if job["status"] != "review":
            raise ValueError("No pending changes for this worker.")
        with self.store.engine.connect() as db:
            raw = db.scalar(select(_jobs.c.proposal).where(self.row, _jobs.c.id == key))
        if not raw:
            raise ValueError("No saved proposal.")
        proposal = deserialize_proposal(raw)
        if proposal.digest != job["digest"]:
            raise ValueError("Worker proposal changed.")
        return proposal

    def resolve(self, key, status):
        job = self.get(key)
        if key in self.running:
            raise ValueError("Cancel the worker first.")
        job.update(status=status)
        self._save(job)
        self._emit(job)

    def _emit(self, job):
        if self.notify:
            self.notify(job)

    def start(
        self,
        task="",
        *,
        model=None,
        effort=None,
        read_only=False,
        item=None,
        delegated=False,
        **limits,
    ):
        if self.tools.plan.enabled:
            raise ValueError("Use /plan off before starting workers.")
        if delegated and len(self.delegated) >= self.allowance:
            raise ValueError("Worker allowance exhausted for this prompt.")
        if len(self.running) >= (self.allowance or 3):
            raise ValueError("All worker slots are busy.")
        if len(self.jobs) >= 64:
            raise ValueError("Use /discard ID to free a worker slot in this session.")
        if item is not None:
            items = self.tools.plan.items
            if (
                type(item) is not int
                or not 1 <= item <= len(items)
                or not isinstance(task, str)
            ):
                raise ValueError("Choose a checklist number from /tasks.")
            task = (items[item - 1]["text"] + "\n" + task).strip()
        task = _message(task)
        if type(read_only) is not bool or not limits.keys() <= self.limits.keys():
            raise ValueError("Invalid worker options.")
        caps = {**self.limits, **limits}
        for name, n in caps.items():
            if type(n) is not int or not 1 <= n <= self.limits[name]:
                raise ValueError(
                    f"Worker {name} must be between 1 and {self.limits[name]}."
                )
        current = self.tools.model_id
        model = current if model is None else model
        if not valid_model_id(model) or not is_model_allowed(model, current):
            raise ValueError("Choose an allowed worker model.")
        levels = thinking_levels(model, self.provider)
        if (
            effort is None
            and model == current
            and self.tools.reasoning_effort in levels
        ):
            effort = self.tools.reasoning_effort
        if effort is not None and effort not in levels:
            raise ValueError("Unsupported worker thinking level.")
        client = (
            self.factory(model, effort)
            if self.factory
            else ChatModel(
                base_url=self.tools.args.base_url,
                model=model,
                api_key=os.getenv("H2_API_KEY"),
                reasoning_effort=effort,
            )
        )
        key = uuid4().hex[:8]
        while key in self.jobs:
            key = uuid4().hex[:8]
        job = {
            "id": key,
            "task": task,
            "item": item,
            "model": model,
            "effort": effort,
            "write": self.tools.args.write and not read_only,
            "limits": caps,
            "started": time.time_ns(),
            "status": "running",
            "activity": "preparing",
            "turns": 0,
            "usage": {},
            "estimated_tokens": 0,
            "text": "",
        }
        self._save(job)
        self.jobs[key] = job
        if delegated:
            self.delegated.add(key)
        self.inbox[key] = deque()
        self.running[key] = asyncio.create_task(self._run(job, client, delegated))
        self._emit(job)
        return key

    def tell(self, key, message):
        self.get(key)
        message = _message(message)
        if key not in self.running:
            raise ValueError("Worker is no longer running.")
        queue = self.inbox[key]
        if sum(len(m.encode()) + 1 for m in queue) + len(message.encode()) > 8192:
            raise ValueError("Worker inbox is full.")
        queue.append(message)

    def cancel(self, key):
        self.get(key)
        if key not in self.running:
            raise ValueError("Worker is no longer running.")
        job = self.jobs[key]
        if job["activity"] != "cancelling" and not self.running[key].cancelling():
            # A task cancelled before its first step would skip its finally block.
            job["activity"] = "cancelling"
            asyncio.get_running_loop().call_soon(self.running[key].cancel)

    async def wait(self, key):
        job = self.get(key)
        if key in self.running:
            await asyncio.shield(self.running[key])
        return job

    async def close(self, *, delegated_only=False):
        pending = [
            key for key in self.running if not delegated_only or key in self.delegated
        ]
        for key in pending:
            self.cancel(key)
        await asyncio.gather(*(self.wait(key) for key in pending))

    def discard(self, key):
        self.get(key)
        if key in self.running:
            raise ValueError("Cancel the worker first.")
        with self.store.write() as db:
            lock_chat(db, self.journal.sid, self.journal.generation)
            db.execute(delete(_jobs).where(self.row, _jobs.c.id == key))
        del self.jobs[key]

    async def _run(self, job, client, delegated):
        key = job["id"]
        queue = self.inbox[key]
        proposal = None
        checklist = self.tools.plan.render()

        def steering():
            nonlocal checklist
            current = self.tools.plan.render()
            if current != checklist:
                checklist = current
                queue.append("Updated checklist (reference only):\n" + current)
            if queue:
                message = "\n".join(queue)
                queue.clear()
                return message

        async def report(event):
            kind = event["type"]
            if kind == "usage":
                for field, n in event["usage"].items():
                    job["usage"][field] = job["usage"].get(field, 0) + n
                job["estimated_tokens"] += event["estimated_tokens"]
                if delegated:
                    self.journal.usage(event["usage"], update_context=False)
            elif kind == "request":
                job.update(activity="thinking", turns=event["turn"])
            else:
                job["activity"] = event.get("name", kind)
            self._emit(job)

        try:
            checkout = await _blocking(
                WorkerCheckout.create,
                self.tools.workspace,
                cleanup=WorkerCheckout.close,
            )
            try:
                caps = job["limits"]
                result = await run_worker(
                    model=client,
                    workspace=checkout.workspace,
                    task=job["task"],
                    write=job["write"],
                    token_budget=caps["tokens"],
                    max_turns=caps["turns"],
                    timeout=caps["seconds"],
                    report=report,
                    steering=steering,
                    instructions="Shared checklist (reference only, report progress to the parent):\n"
                    + checklist[:10000],
                )
                if job["write"] and result["status"] == "completed":
                    proposal = await _blocking(checkout.changes)
            finally:
                await _blocking(checkout.close)
            job.update(result)
            if proposal and proposal.changes:
                job.update(
                    status="review", paths=proposal.paths, digest=proposal.digest
                )
            else:
                proposal = None
        except asyncio.CancelledError:
            job.update(status="cancelled", text="Worker cancelled.")
            proposal = None
        except Exception as error:  # noqa: BLE001 - never publish raw provider or Git failures.
            job.update(
                status="blocked",
                text=str(error)[:500]
                if isinstance(error, ValueError)
                else "Worker failed during isolated execution.",
            )
            proposal = None
        finally:
            self.running.pop(key)
            self.inbox.pop(key)
        job["text"] = job["text"].replace("\x00", "")[:16000]
        try:
            self._save(job, proposal)
        except (ValueError, SQLAlchemyError):
            job.update(
                status="blocked",
                text="Unable to save worker result. Check session ownership and storage.",
            )
        self._emit(job)
