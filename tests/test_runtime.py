"""Test the installed harness independently of external model credentials."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock

from harness2.demo import _tool, demonstrate
from harness2.engine import baseline, digest
from harness2.provider import ChatModel
from harness2.runtime import run_agent
from harness2.sessions import MemorySession
from harness2.workspace import WorkspaceTools


def proposal(**policy):
    return {"schema": 1, "base": digest(baseline()), "policy": policy}


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        self.session = MemorySession([])
        self.tools = WorkspaceTools(
            workspace=self.workspace, catalog={}, session=self.session
        )

    async def test_demo(self):
        await demonstrate()

    async def test_update_applies_on_next_request(self):
        patch = proposal(
            planning="plan_first", guidance="Use cents.", context_messages=4
        )
        model = AsyncMock(
            side_effect=[
                _tool("propose_patch", patch=patch),
                {"content": "My plan"},
                {"content": "Done"},
            ]
        )
        result = await run_agent(model=model, tools=self.tools, prompt="Task")
        self.assertEqual(result, {"status": "completed", "text": "Done", "turns": 3})
        second, schemas = model.await_args_list[1].args
        self.assertEqual(schemas, [])
        self.assertIn("Use cents.", second[1]["content"])
        self.assertIn(self.session.inspect()["digest"], second[0]["content"])
        self.assertTrue(model.await_args_list[2].args[1])

    async def test_policy_limits_and_isolation(self):
        for policy in (
            {"context_messages": True},
            {"context_messages": 61},
            {"planning": "never"},
            {"guidance": " "},
            {"guidance": "x" * 1501},
            {"write": True},
            {},
        ):
            with self.assertRaises(ValueError):
                self.session.propose(proposal(**policy))
        patch = proposal(guidance="Apply only in my session")
        with self.assertRaises(ValueError):
            MemorySession([], frozen=True).propose(patch)
        changed = self.session.propose(patch)
        self.assertEqual(MemorySession([]).inspect()["spec"], baseline())
        with self.assertRaises(ValueError):
            self.session.propose(patch)
        self.assertEqual(self.session.revert(changed["digest"])["spec"], baseline())

    async def test_file_permissions_and_stale_edit(self):
        (self.workspace / "link").symlink_to(self.workspace)
        (self.workspace / ".env").write_text("secret")
        target = self.workspace / "a"
        target.write_text("one two")
        for path in ("../a", "/a", "link/a", ".env", ".git/config", ".h2/db"):
            with self.assertRaises(ValueError):
                await self.tools.call("read_file", {"path": path})
        with self.assertRaises(ValueError):
            await self.tools.call("create_file", {"path": "other", "content": "test"})
        read = await self.tools.call("read_file", {"path": "a"})
        target.write_text("one three")
        writable = WorkspaceTools(
            workspace=self.workspace, catalog={}, session=self.session, allow_write=True
        )
        with self.assertRaisesRegex(ValueError, "stale"):
            await writable.call(
                "edit_file",
                {
                    "path": "a",
                    "old": "one",
                    "new": "two",
                    "expected_digest": read["digest"],
                },
            )
        self.assertEqual(target.read_text(), "one three")

    async def test_ignored_file_in_subdirectory_still_blocks_completion(self):
        await asyncio.to_thread(
            subprocess.run, ["git", "init", "-q", self.workspace], check=True
        )
        (self.workspace / ".gitignore").write_text("*.txt\n")
        sub = self.workspace / "sub"
        sub.mkdir()
        session = MemorySession(["contract"])
        session.propose(
            {
                "base": digest(baseline()),
                "schema": 1,
                "add_rules": [
                    {
                        "id": "contract",
                        "when": {"changed_paths": ["sub/*.txt"]},
                        "before": "finish",
                        "actions": [{"check": "contract"}],
                        "on_failure": {
                            "return_to": "repair",
                            "max_retries": 1,
                            "exhausted": "report_blocked",
                        },
                    }
                ],
            }
        )
        tools = WorkspaceTools(
            workspace=sub,
            catalog={"contract": [sys.executable, "-c", "raise SystemExit(7)"]},
            session=session,
            allow_write=True,
        )
        await tools.call("create_file", {"path": "test.txt", "content": "hello"})
        model = AsyncMock(return_value={"content": "Success"})
        result = await run_agent(model=model, tools=tools, prompt="Task")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(model.await_count, 2)
        self.assertIn("contract (exit 7)", result["text"])
        self.assertNotIn("Success", result["text"])

    async def test_revert_cannot_clear_failed_gate(self):
        self.tools.verify = AsyncMock(
            side_effect=[
                [{"name": "test", "ok": False, "exit_code": 1, "max_retries": 1}],
                [],
            ]
        )
        self.tools.snapshot = AsyncMock(return_value=MemorySession(["test"]).inspect())
        result = await run_agent(
            model=AsyncMock(return_value={"content": "Done"}),
            tools=self.tools,
            prompt="Task",
        )
        self.assertEqual(result["status"], "blocked")
        self.assertIn("missing", result["text"])

    async def test_unavailable_or_malformed_calls(self):
        bad = _tool("propose_patch", patch=proposal(guidance="x"))
        bad["tool_calls"][0]["function"]["arguments"] = '{"patch":{}, "patch":{}}'
        model = AsyncMock(
            side_effect=[bad, _tool("shell", command="unknown"), {"content": "Done"}]
        )
        await run_agent(model=model, tools=self.tools, prompt="Task")
        for call in model.await_args_list[1:]:
            self.assertIn("error", json.loads(call.args[0][-1]["content"]))
        self.assertEqual(self.session.inspect()["spec"], baseline())

    def test_remote_http_rejected(self):
        with self.assertRaises(ValueError):
            ChatModel(base_url="http://example.org/v1", model="test", api_key="private")


@unittest.skipUnless(
    os.environ.get("H2_RUN_E2E") == "1", "requires loopback sockets and installed CLI"
)
class DirectModelTest(unittest.TestCase):
    def test_cli_provider_and_persistent_sessions(self):
        requests = []

        class Provider(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers.get("Authorization"), body))
                answer = (
                    _tool(
                        "propose_patch",
                        patch=proposal(guidance="Keep amounts in cents."),
                    )
                    if len(requests) == 1
                    else {"role": "assistant", "content": "Done"}
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    json.dumps({"choices": [{"message": answer}]}).encode()
                )

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as root:
            env = {
                **os.environ,
                "H2_DATABASE_URL": f"sqlite:///{root}/test.db",
                "H2_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                "H2_API_KEY": "test-only",
                "H2_MODEL": "example",
            }
            workspace = Path(root) / "checkout"
            workspace.mkdir()

            def cli(*args):
                process = subprocess.run(
                    ["h2", *args],
                    env=env,
                    cwd=workspace,
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=20,
                )
                self.assertEqual(process.returncode, 0, process.stderr)
                self.assertNotIn("test-only", process.stdout + process.stderr)
                return json.loads(process.stdout)

            def run(*args):
                return cli("run", "Task", "--json", "--project", "billing", *args)

            first = run("--session", "first")
            self.assertEqual(first["draft_sequence"], 1)
            self.assertEqual(
                requests[0][:2], ("/v1/chat/completions", "Bearer test-only")
            )
            self.assertEqual(requests[0][2]["model"], "example")
            names = {tool["function"]["name"] for tool in requests[0][2]["tools"]}
            self.assertIn("propose_patch", names)
            self.assertNotIn("edit_file", names)
            self.assertIn(
                "Keep amounts in cents.", requests[1][2]["messages"][1]["content"]
            )
            cli("save", "first", "--as", "v1", "--expect", first["digest"])
            cli("promote", "billing", "v1", "--expect", "0")
            self.assertEqual(run()["version"], "v1")
            self.assertEqual(run("--clean", "--frozen")["digest"], digest(baseline()))
            self.assertEqual(run("--resume", "first")["digest"], first["digest"])
            messages = requests[-1][2]["messages"]
            self.assertEqual(messages[-2], {"role": "assistant", "content": "Done"})
            first_chat = next(
                row
                for row in cli("sessions", "billing")
                if row["session_id"] == "first"
            )
            self.assertEqual(first_chat["count"], 2)
            self.assertEqual(run("--version", "v1")["digest"], first["digest"])
