"""Verify the Rust terminal with real session services and a scripted HTTP model."""

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from harness2.demo import _tool


@unittest.skipUnless(
    os.getenv("H2_NATIVE_CORE")
    and os.getenv("H2_RUN_E2E") == "1"
    and os.name == "posix",
    "requires the compiled Rust runtime and a POSIX terminal",
)
class NativeTerminalTest(unittest.TestCase):
    def test_shell_ui_approval_todos_and_resume(self):
        import pexpect

        requests = []
        responses = iter(
            [
                _tool("todo", action="add", text="Write the probe"),
                _tool("create_file", path="probe.txt", content="native\n"),
                _tool("todo", action="done", item=1),
                {"role": "assistant", "content": "Native turn verified."},
            ]
        )

        class Provider(BaseHTTPRequestHandler):
            def do_POST(self):
                requests.append(
                    json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                )
                reply = next(responses)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "choices": [{"message": reply}],
                            "usage": {"prompt_tokens": 7500, "completion_tokens": 50},
                        }
                    ).encode()
                )

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "repo"
            work.mkdir()
            env = {
                **os.environ,
                "H2_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                "H2_MODEL": "fixture",
                "H2_PROVIDER": "chat",
                "H2_CONTEXT_WINDOW": "10000",
                "H2_DATABASE_URL": f"sqlite:///{root / 'state.db'}",
                "H2_NATIVE_PYTHON": sys.executable,
                "XDG_STATE_HOME": str(root / "state"),
                "TERM": "xterm-256color",
            }
            env.pop("H2_API_KEY", None)

            def launch(*flags):
                return pexpect.spawn(
                    os.environ["H2_NATIVE_CORE"],
                    ["--project", "native", "--write", "--ask", "--no-stream", *flags],
                    env=env,
                    cwd=str(work),
                    dimensions=(32, 112),
                    encoding="utf8",
                    timeout=15,
                )

            proc = launch("--session", "one")
            try:
                proc.expect_exact("Enter send")
                proc.send("Make a tiny file and track the task.\r")
                proc.expect_exact("Allow create_file?")
                self.assertFalse((work / "probe.txt").exists())
                proc.send("allow\r")
                proc.expect_exact("Native turn verified.")
                self.assertEqual((work / "probe.txt").read_text(), "native\n")
                self.assertEqual(len(requests), 4)
                # Reopen the transcript after a full terminal and host restart.
                proc.send("/quit\r")
                proc.expect(pexpect.EOF)
            finally:
                proc.close(force=True)
            self.assertEqual(proc.exitstatus, 0)

            proc = launch("--resume", "one")
            try:
                proc.expect_exact("Native turn verified.")
                proc.expect_exact("Todo 1/1")
                proc.expect_exact("75%")
                proc.send("/new --session two\r")
                proc.expect_exact("two")
                proc.sendcontrol("r")
                proc.expect_exact("Resume")
                proc.send("\r")
                proc.expect_exact("Native turn verified.")
                proc.send("/undo\r")
                proc.expect_exact("Undid workspace change")
                proc.send("/quit\r")
                proc.expect(pexpect.EOF)
            finally:
                proc.close(force=True)
            self.assertEqual(proc.exitstatus, 0)
            self.assertFalse((work / "probe.txt").exists())
