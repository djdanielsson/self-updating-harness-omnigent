"""Hosted Harness² terminals share Omnigent's session and runner authorization."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from harness2.omnigent_terminal import prepare_pane


class HostedSelectionTest(unittest.TestCase):
    def test_only_explicitly_container_isolated_harness2(self):
        def select(name, sandbox):
            spec = SimpleNamespace(
                executor=SimpleNamespace(harness_kind=name),
                os_env=SimpleNamespace(sandbox=sandbox),
            )
            return prepare_pane(spec, "conv_test", None, "/bin/h2-native")

        outer = SimpleNamespace(type="none")
        self.assertIsNone(select("pi", outer))
        self.assertIsNone(select("harness2", None))
        self.assertIsNone(select("harness2", SimpleNamespace(type="linux_bwrap")))
        self.assertIsNotNone(select("harness2", outer))


@unittest.skipUnless(
    os.getenv("H2_TEST_HOSTED") == "1", "needs patched Omnigent and tmux"
)
class HostedPaneTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_tmux_session(self):
        from omnigent.inner.datamodel import OSEnvSandboxSpec
        from omnigent.runner.native.orchestration import _auto_create_repl_terminal
        from omnigent.runner.resource_registry import SessionResourceRegistry
        from omnigent.spec import load
        from omnigent.terminals.registry import TerminalRegistry

        sid = "conv_terminal"
        agent = load(Path("examples/omnigent/agent.yaml").resolve())
        agent.os_env.sandbox = OSEnvSandboxSpec(type="none")
        unavailable = False
        turns = []
        items = []
        events = []

        def message(role, text):
            items.append(
                {
                    "type": "message",
                    "role": role,
                    "id": str(len(items) + 1),
                    "content": [
                        {
                            "type": "input_text" if role == "user" else "output_text",
                            "text": text,
                        }
                    ],
                }
            )

        message("user", "Original chat")
        message("assistant", "Shared history")

        def handle(request):
            if (
                unavailable
                or request.headers.get("authorization") != "Bearer runner-only"
            ):
                return httpx.Response(401)
            base = f"/v1/sessions/{sid}"
            if request.method == "PATCH" and request.url.path == base:
                return httpx.Response(200, json={})
            if request.method == "GET" and request.url.path == base + "/items":
                after = request.url.params.get("after")
                return httpx.Response(
                    200, json={"data": items[int(after) :] if after else items[::-1]}
                )
            if request.method == "POST" and request.url.path == base + "/events":
                event = json.loads(request.content)
                turns.append(event)
                if event["type"] == "message":
                    message("user", event["data"]["content"][0]["text"])
                    message("assistant", "Reply from Omnigent")
                return httpx.Response(200, json={})
            self.fail(f"Unexpected route {request.url.path}")

        async def expect(pane, text):
            for _ in range(80):
                screen = await pane.read()
                if text in screen.get("screen", ""):
                    return screen["screen"]
                await asyncio.sleep(0.1)
            self.fail(f"Missing {text!r} in {screen}")

        with (
            tempfile.TemporaryDirectory() as root,
            patch.dict(
                os.environ,
                {
                    "HOME": root,
                    "OMNIGENT_RUNNER_WORKSPACE": root,
                    "H2_API_KEY": "private",
                },
            ),
        ):
            terminals = TerminalRegistry()
            registry = SessionResourceRegistry(terminals, Path(root))
            async with httpx.AsyncClient(
                base_url="https://test.invalid",
                headers={"authorization": "Bearer runner-only"},
                transport=httpx.MockTransport(handle),
            ) as client:

                async def launch():
                    resource = await _auto_create_repl_terminal(
                        sid,
                        registry,
                        lambda _, event: events.append(event),
                        server_client=client,
                        agent_spec=agent,
                    )
                    self.assertEqual(resource.id, "terminal_tui_main")
                    self.assertEqual(events[-1]["type"], "session.resource.created")
                    pane = terminals.get(sid, "tui", "main")
                    self.assertFalse(pane.inherit_env)
                    self.assertNotIn("H2_API_KEY", pane.env)
                    self.assertEqual(pane.args[0], "omnigent")
                    # Unrelated local clients cannot submit or read a turn.
                    reader, writer = await asyncio.open_unix_connection(pane.args[1])
                    self.assertEqual(await asyncio.wait_for(reader.read(), 3), b"")
                    writer.close()
                    await writer.wait_closed()
                    await pane._tmux_output(
                        "wait-for", "-S", "omnigent-start-on-attach"
                    )
                    return pane

                try:
                    pane = await launch()
                    await expect(pane, "Shared history")
                    unavailable = True
                    await pane.send("/refresh")
                    await expect(pane, "Chat unavailable (401)")
                    unavailable = False
                    await pane.send("/refresh")
                    await expect(pane, "Reconnected to Chat")
                    await pane.send("from terminal")
                    screen = await expect(pane, "Reply from Omnigent")
                    self.assertEqual(screen.count("from terminal"), 1)
                    await pane.send(keys="Escape")
                    await expect(pane, "Interrupt requested")
                    self.assertTrue(
                        await registry.close_terminal(sid, "terminal_tui_main")
                    )
                    pane = await launch()
                    await expect(pane, "Reply from Omnigent")
                    self.assertEqual(
                        [event["type"] for event in turns], ["message", "interrupt"]
                    )
                    self.assertEqual(
                        turns[0]["data"]["content"][0]["text"], "from terminal"
                    )
                finally:
                    await terminals.cleanup_conversation(sid)
