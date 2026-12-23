import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from harness2.extensions import Extensions


class ExtensionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.work = self.root / "project"
        self.work.mkdir()
        self.approve = AsyncMock(return_value=True)

    def config(self, **settings):
        path = self.root / "config.json"
        path.write_text(json.dumps(settings))
        return Extensions(path, self.work, self.approve)

    async def test_config_and_skills_and_command_permissions(self):
        with self.assertRaises(ValueError):
            self.config(fetch_hosts="evil.example.org")
        with self.assertRaises(ValueError):
            Extensions(self.work, self.work, self.approve)
        folder = self.root / "skills" / "review"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("Use small tests.")
        cmd = {
            "argv": [sys.executable, "-I", "-c", "import sys;print(sys.argv[1])"],
            "description": "echo",
            "parameters": {"type": "object"},
        }
        async with self.config(
            skills=str(folder.parent), commands={"echo": cmd}
        ) as tools:
            self.assertIn(
                "small", (await tools.call("ext_skill_review", {}))["guidance"]
            )
            self.approve.assert_not_called()
            args = {"input": "quotes ' and $variables"}
            self.assertEqual(
                json.loads((await tools.call("ext_echo", args))["output"]), args
            )
            self.approve.return_value = False
            self.assertIn("error", await tools.call("ext_echo", args))

    async def test_fetch_and_search_validate_destination_and_limit_body(self):
        def handle(request):
            self.assertEqual(request.url.host, "safe.invalid")
            if request.url.path == "/search":
                self.assertEqual(request.url.params["q"], "my query")
            return httpx.Response(200, content=b"z" * 10000)

        client = httpx.AsyncClient

        def factory(**kwargs):
            return client(transport=httpx.MockTransport(handle), **kwargs)

        with patch("harness2.extensions.httpx.AsyncClient", factory):
            async with self.config(
                fetch_hosts=["safe.invalid"], search_url="https://safe.invalid/search"
            ) as tools:
                for url in [
                    "http://safe.invalid",
                    "https://other.invalid",
                    "https://user@safe.invalid",
                ]:
                    with self.assertRaises(ValueError):
                        await tools.call("ext_fetch", {"url": url})
                for tool, params in [
                    ("ext_fetch", {"url": "https://safe.invalid"}),
                    ("ext_search", {"query": "my query"}),
                ]:
                    result = await tools.call(tool, params)
                    self.assertEqual(len(result["untrusted_text"]), 8192)

    async def test_pull_diagnostics(self):
        script = self.root / "server.py"
        script.write_text(r"""
import json,sys
stream=sys.stdin.buffer
for method in ["initialize","initialized","textDocument/didOpen","textDocument/diagnostic"]:
    n=int(stream.readline().split(b":")[1])
    stream.readline()
    msg=json.loads(stream.read(n))
    assert msg["method"]==method
    if "id" in msg:
        raw=json.dumps({"jsonrpc":"2.0","id":msg["id"],"result":{"items":[{"message":"example"}]}}).encode()
        sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n"%len(raw)+raw)
        sys.stdout.buffer.flush()
""")
        (self.work / "file.py").write_text("pass")
        async with self.config(lsp=[sys.executable, "-I", str(script)]) as tools:
            result = await tools.call("ext_diagnostics", {"path": "file.py"})
            self.assertEqual(result["items"][0]["message"], "example")
            with self.assertRaises(ValueError):
                await tools.call("ext_diagnostics", {"path": "../server.py"})

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP dependency")
    async def test_stdio_mcp_roundtrip(self):
        script = self.root / "server.py"
        script.write_text("""from mcp.server.fastmcp import FastMCP
server=FastMCP("fixture")
@server.tool()
def greet(name:str) -> str:
    return "hello "+name
server.run(transport="stdio")
""")
        async with self.config(
            servers={"local": [sys.executable, "-I", str(script)]}
        ) as tools:
            result = await tools.call("ext_local_greet", {"name": "World"})
            self.assertIn("hello World", result["content"])
            self.approve.assert_awaited_once()
