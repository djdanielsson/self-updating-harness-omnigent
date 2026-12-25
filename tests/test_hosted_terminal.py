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
        selected = []
        shell = []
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
                patch_body = json.loads(request.content)
                if "model_override" in patch_body:
                    selected.append(patch_body["model_override"])
                return httpx.Response(200, json={})
            if request.method == "GET" and request.url.path == base:
                return httpx.Response(
                    200,
                    json={
                        "model_override": selected[-1] if selected else None,
                        "context_window": 2000,
                        "last_total_tokens": 600,
                    },
                )
            if (
                request.method == "POST"
                and request.url.path == base + "/resources/environments/default/shell"
            ):
                shell.append(json.loads(request.content)["command"])
                if shell[-1] == "denied":
                    return httpx.Response(403)
                return httpx.Response(
                    200,
                    json={
                        "stdout": "Shell worked",
                        "stderr": "test stderr",
                        "exit_code": 7,
                    },
                )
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
                    "H2_MODEL": "base",
                    "H2_ALLOWED_MODELS": "base vendor/fast",
                    "XDG_CONFIG_HOME": root,
                },
            ),
        ):
            os.environ.pop("H2_MAX_TURNS", None)
            os.environ.pop("H2_CONFIG", None)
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
                    await pane.send("/models")
                    await expect(pane, "2. vendor/fast")
                    await pane.send("/model unavailable")
                    await expect(pane, "Model unavailable")
                    await pane.send("/", keys="Tab")
                    await expect(pane, "Insert command")
                    await pane.send(keys="Enter Enter")
                    await expect(pane, "Select model")
                    await pane.send(keys="Down Enter")
                    await expect(pane, "Selected vendor/fast")
                    await pane.send("/context")
                    screen = await expect(pane, "600 / 2,000 tokens (30%)")
                    self.assertIn("Response limit  Unlimited", screen)
                    with patch.dict(os.environ, {"H2_MAX_TURNS": "100"}):
                        await pane.send("/status")
                        await expect(pane, "100 model responses per request")
                    await pane.send("/shell echo test")
                    screen = await expect(pane, "Exit 7")
                    self.assertIn("Shell worked", screen)
                    self.assertIn("test stderr", screen)
                    await pane.send("!denied")
                    await expect(pane, "failed (403)")
                    await pane.send("/unknown")
                    await expect(pane, "Unknown hosted command")
                    self.assertEqual(shell, ["echo test", "denied"])
                    self.assertEqual(selected, ["vendor/fast"])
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


@unittest.skipUnless(os.getenv("H2_TEST_HOSTED") == "1", "needs installed picker hooks")
class HostedModelPickerTest(unittest.IsolatedAsyncioTestCase):
    async def test_runner_route_to_web_session_snapshot(self):
        from unittest.mock import Mock

        from fastapi import FastAPI
        from omnigent.entities.conversation import Conversation
        from omnigent.runner.model_option_routes import register_model_option_routes
        from omnigent.server.routes._sessions import orchestration as api

        from omnigent.community.harness.harness2.app import Harness2App

        app = FastAPI()
        sid = "conv_h2_picker"
        register_model_option_routes(
            app,
            _claude_model_options_rows={},
            _codex_native_model_options=None,
            _opencode_native_model_options=None,
            _resolve_session_agent_spec=None,
            _resolve_session_claude_launch_config=None,
            _resolve_session_skills=None,
            _session_cursor_model_names={},
            _session_spec_cache={},
            server_client=None,
            _session_harness_name=lambda session: (
                "harness2" if session == sid else "pi"
            ),
        )
        conv = Conversation(
            id=sid,
            created_at=1,
            updated_at=1,
            root_conversation_id=sid,
            agent_id="agent_test",
            harness_override="harness2",
            pending_elicitation_count=0,
        )

        async def snapshot():
            return await api._get_session_snapshot(
                Mock(),
                sid,
                conversation=conv,
                include_items=False,
                include_live_status=False,
                include_usage=False,
            )

        configured = ["base", "vendor/fast", *(f"vendor/model-{i}" for i in range(100))]
        env = {
            "H2_MODEL": "base",
            "H2_ALLOWED_MODELS": " ".join([*configured, "vendor/fast", "bad!id"]),
            "H2_BASE_URL": "https://example.invalid",
            "H2_API_KEY": "private",
        }
        with patch.dict(os.environ, env, clear=True):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://runner"
            ) as client:
                with (
                    patch("omnigent.runtime.get_runner_client", return_value=client),
                    patch("omnigent.runtime.get_runner_router", return_value=None),
                ):
                    other = await client.get("/v1/sessions/other/model-options")
                    self.assertEqual(other.json(), {"models": []})
                    await snapshot()
                    if task := api._model_options_inflight.get(sid):
                        await asyncio.wait_for(task, 3)
                    result = await snapshot()
                    self.assertTrue(result.inference_configured)
                    self.assertEqual(result.llm_model, "base")
                    self.assertEqual(
                        [row.id for row in result.model_options],
                        configured,
                    )
                    self.assertNotIn("private", result.model_dump_json())
                    conv.model_override = "vendor/fast"
                    changed = await snapshot()
                    self.assertEqual(changed.model_override, "vendor/fast")
                    self.assertEqual(
                        Harness2App._model_choice(changed)[1], "vendor/fast"
                    )
                    with self.assertRaisesRegex(ValueError, "allowlist"):
                        Harness2App._model_choice(
                            SimpleNamespace(model_override="other")
                        )
