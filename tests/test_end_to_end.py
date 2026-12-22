"""Exercise the installed CLI, HTTP controller, stdio MCP and Git working tree together."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


@unittest.skipUnless(
    os.getenv("H2_RUN_E2E") == "1", "requires installed commands and localhost"
)
class WorkflowTest(unittest.IsolatedAsyncioTestCase):
    async def test_native_companion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "app"
            await asyncio.to_thread(
                subprocess.run, ["git", "init", "--quiet", repo], check=True
            )
            catalog = root / "catalog.json"
            catalog.write_text(
                json.dumps({"billing.test": [sys.executable, "verify.py"]})
            )
            (repo / "verify.py").write_text("raise SystemExit(0)\n")
            owner = dict(
                os.environ, H2_DATABASE_URL=f"sqlite:///{root / 'controller.sqlite'}"
            )
            cli = shutil.which("h2")
            companion = shutil.which("h2-mcp")
            self.assertIsNotNone(cli)
            self.assertIsNotNone(companion)

            async def command(*args):
                proc = await asyncio.create_subprocess_exec(
                    cli,
                    *args,
                    cwd=root,
                    env=owner,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                stdout, stderr = await proc.communicate()
                self.assertEqual(proc.returncode, 0, stderr.decode())
                result = json.loads(stdout)
                self.assertNotIn("token", result)
                return result

            async def new(session, *flags):
                return await command(
                    "new",
                    "billing",
                    "--session",
                    session,
                    "--catalog",
                    catalog,
                    "--token-file",
                    root / session,
                    *flags,
                )

            first = await new("first")
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            url = f"http://127.0.0.1:{port}"
            server = await asyncio.create_subprocess_exec(
                cli,
                "serve",
                "--port",
                str(port),
                cwd=root,
                env=owner,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            @asynccontextmanager
            async def connect(session):
                params = StdioServerParameters(
                    command=companion,
                    cwd=repo,
                    env={
                        "H2_URL": url,
                        "H2_TOKEN_FILE": str(root / session),
                        "H2_WORKSPACE": str(repo),
                        "H2_CATALOG": str(catalog),
                    },
                )
                async with (
                    stdio_client(params) as streams,
                    ClientSession(*streams) as client,
                ):
                    await client.initialize()
                    yield client

            try:
                async with httpx.AsyncClient(trust_env=False, timeout=1) as http:
                    for _ in range(100):
                        try:
                            if (await http.get(url + "/healthz")).status_code == 200:
                                break
                        except httpx.ConnectError:
                            pass
                        await asyncio.sleep(0.1)
                    else:
                        self.fail("controller failed to start")

                patch = {
                    "schema": 1,
                    "base": first["digest"],
                    "add_rules": [
                        {
                            "id": "billing-change",
                            "when": {"changed_paths": ["verify.py"]},
                            "before": "finish",
                            "actions": [{"check": "billing.test"}],
                            "on_failure": {
                                "return_to": "repair",
                                "max_retries": 1,
                                "exhausted": "report_blocked",
                            },
                        }
                    ],
                }
                async with connect("first") as client:
                    tools = {tool.name for tool in (await client.list_tools()).tools}
                    self.assertEqual(
                        tools,
                        {"inspect", "plan", "run_checks", "propose_patch", "revert"},
                    )
                    result = await client.call_tool("propose_patch", {"patch": patch})
                    self.assertFalse(result.isError, result.content)
                    digest = result.structuredContent["digest"]
                    self.assertNotEqual(digest, first["digest"])
                    run = await client.call_tool("run_checks")
                    self.assertFalse(run.isError, run.content)
                    self.assertTrue(run.structuredContent["receipts"][0]["ok"])
                    await command("save", "first", "--as", "v1", "--expect", digest)
                    await command("promote", "billing", "v1", "--expect", "0")
                    await command("revoke", "first")
                    self.assertTrue((await client.call_tool("inspect")).isError)

                project = await new("project")
                clean = await new("clean", "--clean", "--frozen")
                self.assertEqual(project["digest"], digest)
                self.assertEqual(clean["digest"], first["digest"])
                await command("restore", "billing", "baseline", "--expect", "1")
                async with connect("project") as client:
                    (repo / "verify.py").write_text("raise SystemExit(4)\n")
                    run = await client.call_tool("run_checks")
                    self.assertEqual(
                        run.structuredContent["receipts"][0]["exit_code"], 4
                    )
                async with connect("clean") as client:
                    self.assertEqual(
                        (await client.call_tool("plan")).structuredContent["checks"], []
                    )
                    self.assertTrue(
                        (
                            await client.call_tool("propose_patch", {"patch": patch})
                        ).isError
                    )
                self.assertEqual((await new("after"))["digest"], first["digest"])
            finally:
                if server.returncode is None:
                    server.terminate()
                await server.wait()
