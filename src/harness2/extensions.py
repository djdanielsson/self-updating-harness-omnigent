"""Opt-in extensions. Only an operator configuration can launch external programs."""

import asyncio
import json
import os
import re
from contextlib import AsyncExitStack
from pathlib import Path

import httpx

from .config import unique_properties
from .process import cancellable, execute

_NAME = re.compile(r"[a-zA-Z0-9_-]{1,60}")


def _command(args):
    if (
        not isinstance(args, list)
        or not args
        or not all(isinstance(s, str) and s and "\0" not in s for s in args)
    ):
        raise ValueError("An extension command must be a nonempty argument array.")
    if not Path(args[0]).is_absolute():
        raise ValueError("Extension executables must be absolute paths.")
    return args


class Extensions:
    def __init__(self, config_path, workspace, approve):
        self.workspace = workspace
        self.approve = approve
        self.config = {}
        if config_path:
            source = config_path.expanduser().resolve(strict=True)
            if source.is_relative_to(workspace):
                raise ValueError(
                    "Use a trusted extension configuration outside the checkout."
                )
            self.config = json.loads(
                source.read_text(encoding="utf-8"), object_pairs_hook=unique_properties
            )
            if not isinstance(self.config, dict) or self.config.keys() - {
                "skills",
                "commands",
                "servers",
                "fetch_hosts",
                "search_url",
                "lsp",
            }:
                raise ValueError("Invalid extension configuration.")
        hosts = self.config.get("fetch_hosts", [])
        if (
            not isinstance(hosts, list)
            or not all(isinstance(h, str) and h for h in hosts)
            or any(
                not isinstance(self.config.get(k, {}), dict)
                for k in ("commands", "servers")
            )
            or any(
                not isinstance(self.config.get(k, ""), str)
                for k in ("skills", "search_url")
            )
        ):
            raise ValueError("Invalid extension settings.")
        for record in self.config.get("commands", {}).values():
            if (
                not isinstance(record, dict)
                or not isinstance(record.get("description"), str)
                or not isinstance(record.get("parameters"), dict)
            ):
                raise ValueError("Invalid command extension.")  # noqa: TRY004 - configuration error
            _command(record.get("argv"))
        self.registry = {}

    def add(self, name, description, action, params=None, field=None):
        if not _NAME.fullmatch(name) or "ext_" + name in self.registry:
            raise ValueError("Invalid or duplicate extension name.")
        if field:
            params = {
                "type": "object",
                "properties": {field: {"type": "string"}},
                "additionalProperties": False,
                "required": [field],
            }
        schema = {
            "type": "function",
            "function": {
                "name": "ext_" + name,
                "description": description,
                "parameters": params,
            },
        }
        self.registry["ext_" + name] = (schema, action)

    async def __aenter__(self):
        self.registry.clear()
        self.stack = AsyncExitStack()
        try:
            await self.load()
        except BaseException:
            await self.stack.aclose()
            raise
        return self

    async def __aexit__(self, *exc):
        await self.stack.aclose()

    async def load(self):
        cfg = self.config
        folder = cfg.get("skills")
        if folder:
            root = Path(folder).expanduser().resolve(strict=True)
            if root.is_relative_to(self.workspace):
                raise ValueError("Skills must be in an operator-owned directory.")
            for file in sorted(root.glob("*/SKILL.md"))[:32]:
                if file.resolve().is_relative_to(root) and file.stat().st_size <= 8192:
                    self.add(
                        "skill_" + file.parent.name,
                        "Read the " + file.parent.name + " skill as advisory text.",
                        ("skill", file.read_text(encoding="utf-8")),
                        params={"type": "object", "properties": {}},
                    )
        for name, record in cfg.get("commands", {}).items():
            self.add(
                name,
                record["description"],
                ("command", _command(record["argv"])),
                record["parameters"],
            )
        if cfg.get("fetch_hosts"):
            self.add(
                "fetch",
                "Fetch text over HTTPS from an approved host.",
                ("fetch", None),
                field="url",
            )
        if cfg.get("search_url"):
            self.add(
                "search",
                "Search the web through the configured search service.",
                ("search", None),
                field="query",
            )
        if cfg.get("lsp"):
            self.add(
                "diagnostics",
                "Ask the configured language server for diagnostics.",
                ("lsp", _command(cfg["lsp"])),
                field="path",
            )
        for prefix, argv in cfg.get("servers", {}).items():
            await self.connect(prefix, _command(argv))

    async def connect(self, prefix, argv):
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
        except ImportError:
            raise ValueError(
                "Install harness2-omnigent[companion] to use MCP tools."
            ) from None
        server = StdioServerParameters(
            command=argv[0],
            args=argv[1:],
            cwd=str(self.workspace),
            env={"PATH": os.getenv("PATH", os.defpath)},
        )
        errors = self.stack.enter_context(
            await asyncio.to_thread(Path(os.devnull).open, "w")
        )
        streams = await self.stack.enter_async_context(
            stdio_client(server, errlog=errors)
        )
        client = await self.stack.enter_async_context(ClientSession(*streams))
        async with asyncio.timeout(25):
            await client.initialize()
            tools = await client.list_tools()
        for tool in tools.tools[:64]:
            self.add(
                prefix + "_" + tool.name,
                tool.description or tool.name,
                ("mcp", (client, tool.name)),
                tool.inputSchema,
            )

    def schemas(self):
        return [entry[0] for entry in self.registry.values()]

    async def call(self, name, arguments):
        _, (kind, config) = self.registry[name]
        if kind == "skill":
            return {"guidance": config}
        if not await self.approve(name, arguments):
            return {"error": "Permission denied."}
        async with asyncio.timeout(60):
            if kind == "command":
                code, output = await cancellable(
                    execute, [*config, json.dumps(arguments)], self.workspace, 45
                )
                return {"exit_code": code, "output": output, "ok": code == 0}
            if kind == "mcp":
                client, tool = config
                result = await client.call_tool(tool, arguments)
                return {
                    "ok": not result.isError,
                    "content": [
                        block.text[:8000]
                        for block in result.content
                        if block.type == "text"
                    ][:4],
                }
            if kind == "lsp":
                return await diagnostics(config, self.workspace, arguments["path"])
            url = httpx.URL(
                arguments["url"] if kind == "fetch" else self.config["search_url"]
            )
            if url.scheme != "https" or url.userinfo or url.port not in (None, 443):
                raise ValueError("Only HTTPS on the default port is supported.")
            if kind == "fetch" and url.host not in self.config["fetch_hosts"]:
                raise ValueError("Host is not on the fetch allowlist.")
            if kind == "search":
                url = url.copy_merge_params({"q": arguments["query"], "format": "json"})
            async with (
                httpx.AsyncClient(
                    trust_env=False, follow_redirects=False, timeout=15
                ) as client,
                client.stream(
                    "GET", url, headers={"accept-encoding": "identity"}
                ) as response,
            ):
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes(4096):
                    body.extend(chunk)
                    if len(body) >= 8192:
                        break
                return {"untrusted_text": body.decode("utf-8", "replace")}


async def diagnostics(argv, workspace, path):
    """Single-file LSP 3.17 pull diagnostics with bounded JSON-RPC messages."""
    from .workspace import _path_parts

    file = workspace.joinpath(*_path_parts(path))
    if (
        file.resolve() != file
        or not file.is_file()
        or file.stat().st_nlink != 1
        or file.stat().st_size > 1024 * 1024
    ):
        raise ValueError("Unsupported diagnostics file.")
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=workspace,
        env={"PATH": os.getenv("PATH", os.defpath)},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )

    async def rpc(method, params, seq=None):
        data = {"jsonrpc": "2.0", "method": method, "params": params}
        if seq:
            data["id"] = seq
        raw = json.dumps(data).encode()
        proc.stdin.write(f"Content-Length: {len(raw)}\r\n\r\n".encode() + raw)
        await proc.stdin.drain()
        if seq:
            for _ in range(100):
                headers = await proc.stdout.readuntil(b"\r\n\r\n")
                size = int(
                    next(
                        line.split(b":", 1)[1]
                        for line in headers.lower().splitlines()
                        if line.startswith(b"content-length:")
                    )
                )
                if not 0 <= size <= 1024 * 1024:
                    raise ValueError("Oversized language server reply.")
                reply = json.loads(await proc.stdout.readexactly(size))
                if reply.get("id") == seq and "method" not in reply:
                    if "error" in reply:
                        raise ValueError("Language server rejected pull diagnostics.")
                    return reply["result"]
            raise ValueError("Too many language server notifications.")

    try:
        await rpc(
            "initialize",
            {
                "processId": None,
                "rootUri": workspace.as_uri(),
                "capabilities": {"textDocument": {"diagnostic": {}}},
            },
            1,
        )
        await rpc("initialized", {})
        doc = {"uri": file.as_uri()}
        lang = {
            ".py": "python",
            ".js": "javascript",
            ".ts": "typescript",
            ".rs": "rust",
        }.get(file.suffix, file.suffix[1:])
        await rpc(
            "textDocument/didOpen",
            {
                "textDocument": {
                    **doc,
                    "languageId": lang,
                    "version": 1,
                    "text": file.read_text(encoding="utf-8"),
                }
            },
        )
        return await rpc("textDocument/diagnostic", {"textDocument": doc}, 2)
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
