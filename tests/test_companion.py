import asyncio
import json
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient

from harness2.cli import make_parser, run_command
from harness2.companion import SessionAPI, create_mcp
from harness2.schema import Unauthorized
from harness2.server import MAX_REQUEST_BYTES, create_app
from harness2.store import Store


def rule_patch(base: str) -> dict:
    return {
        "schema": 1,
        "base": base,
        "add_rules": [
            {
                "id": "verify-contract",
                "when": {"changed_paths": ["packages/**"]},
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


class ControllerTransportTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.directory = Path(directory)
        self.store = Store(f"sqlite:///{self.directory / 'harness.db'}")
        self.addCleanup(self.store.close)
        self.client = self.enterContext(TestClient(create_app(self.store)))

    def test_runner_routes_are_limited_to_one_session(self):
        session = self.store.new("payments", "first", ["contract"])
        other = self.store.new("payments", "second", ["contract"])
        bearer = {"Authorization": f"Bearer {session['token']}"}
        self.assertEqual(self.client.get("/v1/session").status_code, 401)
        own = self.client.get("/v1/session", headers=bearer)
        self.assertEqual(own.json()["session_id"], "first")
        self.assertNotIn("token", own.json())
        self.assertEqual(
            self.client.get("/v1/session/second", headers=bearer).status_code, 404
        )
        self.assertEqual(
            self.client.post("/v1/promote", headers=bearer).status_code, 404
        )

        proposal = rule_patch(session["digest"])
        edited = self.client.post("/v1/session/patch", headers=bearer, json=proposal)
        self.assertEqual(edited.status_code, 200, edited.text)
        updated = edited.json()
        self.assertNotEqual(updated["digest"], session["digest"])
        self.assertEqual(self.store.inspect(other["token"])["digest"], other["digest"])
        self.assertEqual(
            self.client.post(
                "/v1/session/patch", headers=bearer, json=proposal
            ).status_code,
            409,
        )
        undone = self.client.post(
            "/v1/session/revert",
            headers=bearer,
            json={"expected_digest": updated["digest"]},
        )
        self.assertEqual(undone.json()["digest"], session["digest"])
        self.store.revoke("first")
        self.assertEqual(
            self.client.get("/v1/session", headers=bearer).status_code, 401
        )

    def test_malformed_and_oversize_requests(self):
        session = self.store.new("payments", "first", [])
        bearer = {"Authorization": f"Bearer {session['token']}"}
        self.assertEqual(
            self.client.post("/v1/session/patch", headers=bearer, json=[]).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/v1/session/patch",
                headers=bearer,
                content=b'{"schema": 1, "schema": 2}',
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                "/v1/session/patch",
                headers=bearer,
                content=b" " * (MAX_REQUEST_BYTES + 1),
            ).status_code,
            413,
        )

    def test_owner_cli_writes_private_token_and_rotates_independently(self):
        catalog = self.directory / "checks.json"
        catalog.write_text(
            json.dumps({"contract": [sys.executable, "-c", "pass"]}), encoding="utf-8"
        )
        token_path = self.directory / "token"
        parser = make_parser()
        command = parser.parse_args(
            [
                "new",
                "payments",
                "--session",
                "first",
                "--catalog",
                str(catalog),
                "--token-file",
                str(token_path),
                "--clean",
                "--frozen",
            ]
        )
        session = run_command(command, self.store)
        self.assertEqual((session["mode"], session["frozen"]), ("clean", True))
        self.assertNotIn("token", session)
        if sys.platform != "win32":
            self.assertEqual(stat.S_IMODE(token_path.stat().st_mode), 0o600)
        token = token_path.read_text(encoding="utf-8").strip()
        self.assertEqual(self.store.inspect(token)["session_id"], "first")
        with self.assertRaises(FileExistsError):
            run_command(command, self.store)
        self.assertEqual(token_path.read_text(encoding="utf-8").strip(), token)

        new_path = self.directory / "replacement"
        resumed = run_command(
            parser.parse_args(["resume", "first", "--token-file", str(new_path)]),
            self.store,
        )
        self.assertEqual(resumed["digest"], session["digest"])
        self.assertEqual(resumed["runner_generation"], session["runner_generation"] + 1)
        with self.assertRaises(Unauthorized):
            self.store.inspect(token)
        self.assertEqual(
            self.store.inspect(new_path.read_text().strip())["session_id"], "first"
        )


class RunnerTransportTests(unittest.IsolatedAsyncioTestCase):
    def test_capability_is_never_forwarded_to_redirect(self):
        requests = []

        def redirect(request):
            requests.append(request)
            return httpx.Response(
                307, headers={"Location": "https://other.example/v1/session"}
            )

        real_client = httpx.Client

        def mock_client(**options):
            return real_client(transport=httpx.MockTransport(redirect), **options)

        with patch(
            "harness2.companion.httpx.Client", side_effect=mock_client
        ) as client:
            api = SessionAPI("https://harness.example", "session-secret")
        self.addCleanup(api.close)
        with self.assertRaisesRegex(ValueError, "unexpected redirect"):
            api.inspect()
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].headers["Authorization"], "Bearer session-secret")
        self.assertFalse(client.call_args.kwargs["trust_env"])
        with self.assertRaisesRegex(ValueError, "requires HTTPS"):
            SessionAPI("http://harness.example", "session-secret")

    async def test_mcp_uses_current_spec_and_runs_approved_catalog_entry(self):
        workspace = Path(self.enterContext(TemporaryDirectory()))
        await asyncio.to_thread(
            subprocess.run, ["git", "init", "-q", str(workspace)], check=True
        )
        (workspace / "packages").mkdir()
        (workspace / "packages" / "invoice.py").touch()
        script = "from pathlib import Path; raise SystemExit(not Path('packages/invoice.py').is_file())"
        catalog = {"contract": [sys.executable, "-c", script]}
        api = Mock(spec=SessionAPI)
        api.inspect.return_value = {
            "allowed_checks": ["contract"],
            "digest": "current",
            "spec": {"schema": 1, "rules": rule_patch("unused")["add_rules"]},
        }
        mcp = create_mcp(api, workspace, catalog)
        tools = await mcp.list_tools()
        self.assertEqual(
            {tool.name for tool in tools},
            {"inspect", "run_checks", "plan", "propose_patch", "revert"},
        )
        self.assertTrue(all(tool.outputSchema is not None for tool in tools))
        _, result = await mcp.call_tool("run_checks", {})
        self.assertEqual(result["changed_paths"], ["packages/invoice.py"])
        self.assertEqual(result["checks"], ["contract"])
        self.assertEqual(
            result["receipts"], [{"name": "contract", "ok": True, "exit_code": 0}]
        )
        api.inspect.assert_called_once_with()
