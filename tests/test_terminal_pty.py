"""Drive the installed command through a POSIX pseudoterminal."""

import os
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(
    os.getenv("H2_RUN_E2E") == "1" and os.name == "posix",
    "requires installed terminal and pexpect",
)
class TerminalInputTests(unittest.TestCase):
    def test_command_and_enter_in_one_terminal_read(self):
        import pexpect

        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root) / "checkout"
            workspace.mkdir()
            env = {
                **os.environ,
                "TERM": "xterm-256color",
                "XDG_CONFIG_HOME": root,
                "H2_DATABASE_URL": f"sqlite:///{root}/state.db",
                "H2_MODEL": "test",
                "H2_BASE_URL": "https://example.invalid/v1",
            }
            proc = pexpect.spawn(
                "h2",
                ["--project", "test"],
                cwd=str(workspace),
                env=env,
                dimensions=(32, 115),
                encoding="utf-8",
                timeout=15,
            )
            try:
                proc.expect_exact("Enter send")
                proc.send("/tasks add batch-input-check\r")
                proc.expect_exact("1. [ ] batch-input-check")
                proc.expect_exact("Next 1")
                proc.send("/todo start 1\r")
                proc.expect_exact("1. [>] batch-input-check")
                proc.expect_exact("Doing 1")
                proc.send("/todo done 1\r")
                proc.expect_exact("All done")
                proc.send("/quit\r")
                proc.expect(pexpect.EOF)
            finally:
                proc.close(force=True)
            self.assertEqual(proc.exitstatus, 0)
