"""Exercise the standalone workspace tools with real files and Git repositories."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness2.sessions import MemorySession
from harness2.workspace import WorkspaceTools


class WorkspaceFilesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.workspace = Path(root.name) / "workspace"
        self.workspace.mkdir()
        self.checkpoints = Path(root.name) / "checkpoints"
        self.tools = self.build_tools(allow_write=True, checkpoint_dir=self.checkpoints)

    def build_tools(self, **options):
        return WorkspaceTools(
            workspace=self.workspace, catalog={}, session=MemorySession([]), **options
        )

    def write(self, path, content):
        file = self.workspace / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")
        return file

    async def digest(self, path):
        return (await self.tools.call("read_file", {"path": path}))["digest"]

    async def test_recursive_search_is_scoped_and_bounded(self):
        self.write("root.py", "needle\n" * 10)
        self.write("src/main.py", "first line\nNeedle\n")
        self.write("src/.env.local", "needle\n")
        self.write(".venv/hidden.py", "needle\n")
        self.write("src/node_modules/dependency.py", "needle\n")
        (self.workspace / "alias.py").symlink_to("root.py")
        hardlinked = self.write("hardlink.py", "needle\n")
        os.link(hardlinked, self.workspace / "other.py")
        binary = self.workspace / "src/binary.py"
        binary.write_bytes(b"needle\0")
        files = await self.tools.call("find_files", {"pattern": "**/*.py"})
        self.assertEqual(files["files"], ["root.py", "src/binary.py", "src/main.py"])
        self.assertFalse(files["truncated"])
        results = await self.tools.call(
            "grep", {"query": "needle", "path": "src", "ignore_case": True}
        )
        self.assertEqual(
            results["matches"],
            [{"path": "src/main.py", "line": 2, "text": "Needle"}],
        )
        results = await self.tools.call("grep", {"query": "needle", "limit": 1})
        self.assertEqual(len(results["matches"]), 1)
        self.assertTrue(results["truncated"])
        self.write("long.txt", ("needle " + "😀" * 600 + "\n") * 100)
        results = await self.tools.call("grep", {"query": "needle", "path": "long.txt"})
        self.assertTrue(results["truncated"])
        self.assertLess(len(json.dumps(results)), 12 * 1024)

    async def test_durable_checkpoints_cover_each_file_operation(self):
        await self.tools.call("mkdir", {"path": "src"})
        created = await self.tools.call(
            "create_file", {"path": "src/app.py", "content": "old\n"}
        )
        edit = await self.tools.call(
            "edit_file",
            {
                "path": "src/app.py",
                "old": "old",
                "new": "new",
                "expected_digest": created["digest"],
            },
        )
        await self.tools.call(
            "move_file",
            {
                "path": "src/app.py",
                "destination": "src/moved.py",
                "expected_digest": edit["digest"],
            },
        )
        await self.tools.call(
            "delete_file", {"path": "src/moved.py", "expected_digest": edit["digest"]}
        )
        self.assertEqual(
            (self.checkpoints / "history.json").stat().st_mode & 0o777, 0o600
        )

        resumed = self.build_tools(allow_write=True, checkpoint_dir=self.checkpoints)
        self.assertEqual(await resumed.changes(), "Created directory src/\n")
        await resumed.undo()
        self.assertIn("+new", await resumed.changes())
        self.assertEqual((self.workspace / "src/moved.py").read_text(), "new\n")
        await resumed.undo()
        self.assertFalse((self.workspace / "src/moved.py").exists())
        self.assertEqual((self.workspace / "src/app.py").read_text(), "new\n")
        await resumed.undo()
        self.assertEqual((self.workspace / "src/app.py").read_text(), "old\n")
        await resumed.undo()
        await resumed.undo()
        self.assertFalse((self.workspace / "src").exists())
        self.assertEqual(await resumed.undo(), "No workspace changes to undo.")

    async def test_batch_edits_preflight_and_undo_conflicts(self):
        first = self.write("first", "original")
        second = self.write("second", "original")
        edits = [
            {
                "path": path,
                "old": "original",
                "new": "updated",
                "expected_digest": await self.digest(path),
            }
            for path in ("first", "second")
        ]
        with self.assertRaisesRegex(ValueError, "stale"):
            await self.tools.call(
                "edit_files",
                {"edits": [edits[0], edits[1] | {"expected_digest": "0" * 64}]},
            )
        self.assertEqual(first.read_text(), "original")
        self.assertEqual(second.read_text(), "original")

        self.assertEqual(
            len((await self.tools.call("edit_files", {"edits": edits}))["files"]), 2
        )
        second.write_text("external")
        with self.assertRaisesRegex(ValueError, "changed since checkpoint"):
            await self.tools.undo()
        self.assertEqual(first.read_text(), "updated")
        self.assertEqual(second.read_text(), "external")
        second.write_text("updated")
        await self.tools.undo()
        self.assertEqual(first.read_text(), "original")
        self.assertEqual(second.read_text(), "original")

    async def test_failed_batch_rolls_back_prior_writes(self):
        self.write("first", "original")
        self.write("second", "original")
        edits = [
            {
                "path": name,
                "old": "original",
                "new": "updated",
                "expected_digest": await self.digest(name),
            }
            for name in ("first", "second")
        ]
        replace_entry = self.tools._replace_entry

        def fail_second(change, fingerprint):
            if change.path == "second":
                raise OSError("simulated write failure")
            replace_entry(change, fingerprint)

        with (
            patch.object(self.tools, "_replace_entry", side_effect=fail_second),
            self.assertRaises(ValueError),
        ):
            await self.tools.call("edit_files", {"edits": edits})
        self.assertEqual((self.workspace / "first").read_text(), "original")
        self.assertEqual((self.workspace / "second").read_text(), "original")
        self.assertEqual(await self.tools.undo(), "No workspace changes to undo.")

    async def test_write_guards_and_nonempty_directory_undo(self):
        readonly = self.build_tools()
        for name in ("edit_file", "edit_files", "delete_file", "move_file", "mkdir"):
            with self.subTest(name=name):
                self.assertNotIn(
                    name, {s["function"]["name"] for s in readonly.schemas()}
                )
                with self.assertRaises(ValueError):
                    await readonly.call(name, {})
        with self.assertRaises(ValueError):
            await readonly.undo()
        with self.assertRaises(ValueError):
            self.build_tools(
                allow_write=True, checkpoint_dir=self.workspace / "history"
            )
        with self.assertRaises(ValueError):
            await self.tools.call("mkdir", {"path": ".git/unsafe"})
        await self.tools.call("mkdir", {"path": "src"})
        self.write("src/added", "outside the file tools")
        with self.assertRaisesRegex(ValueError, "not empty"):
            await self.tools.undo()
        self.assertTrue((self.workspace / "src/added").is_file())

    async def test_instructions_follow_referenced_directories(self):
        self.write("AGENTS.md", "Root guidance")
        self.write("src/AGENTS.md", "Nested guidance")
        self.write("src/with space/AGENTS.md", "Specific guidance")
        self.write("other/AGENTS.md", "Unrelated guidance")
        text = await self.tools.instructions('Read @"src/with space/new.py" and @src.')
        self.assertLess(text.index("Root guidance"), text.index("Nested guidance"))
        self.assertIn("Specific guidance", text)
        self.assertNotIn("Unrelated guidance", text)
        self.assertEqual(await self.build_tools(files=False).instructions("@src"), "")

    async def test_instructions_include_claudemd_and_full_agents_file(self):
        lines = [f"agent line {number}" for number in range(1, 651)]
        lines.append("LAST_AGENT_MARKER")
        self.write("AGENTS.md", "\n".join(lines) + "\n")
        self.write("CLAUDE.md", "CONSTITUTION_MARKER\n")
        self.write("src/AGENTS.md", "Nested agents marker\n")
        self.write("src/CLAUDE.md", "Nested claude marker\n")
        text = await self.tools.instructions("@src/module.py")
        self.assertIn("LAST_AGENT_MARKER", text)
        self.assertIn("CONSTITUTION_MARKER", text)
        self.assertIn("Nested agents marker", text)
        self.assertIn("Nested claude marker", text)
        self.assertLess(text.index("### AGENTS.md"), text.index("### CLAUDE.md"))
        self.assertLess(text.index("### CLAUDE.md"), text.index("### src/AGENTS.md"))

    async def test_agents_directory_is_readable_but_protected_names_remain_blocked(self):
        self.write(".agents/skills/demo/SKILL.md", "Follow the demo skill.\n")
        self.write(".env", "SECRET=not-for-tools\n")
        result = await self.tools.call(
            "read_file", {"path": ".agents/skills/demo/SKILL.md"}
        )
        self.assertEqual(result["content"], "Follow the demo skill.\n")
        with self.assertRaisesRegex(ValueError, "protected"):
            await self.tools.call("read_file", {"path": ".env"})

    async def test_symlinked_directories_resolve_only_inside_the_workspace(self):
        self.write(".agents/skills/demo/SKILL.md", "Symlinked skill.\n")
        (self.workspace / ".claude").mkdir()
        (self.workspace / ".claude" / "skills").symlink_to(
            "../.agents/skills", target_is_directory=True
        )
        result = await self.tools.call(
            "read_file", {"path": ".claude/skills/demo/SKILL.md"}
        )
        self.assertEqual(result["content"], "Symlinked skill.\n")
        outside = self.workspace.parent / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("outside\n", encoding="utf-8")
        (self.workspace / "escape").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "outside the workspace"):
            await self.tools.call("read_file", {"path": "escape/secret.txt"})

    def git(self, *arguments):
        subprocess.run(
            ["git", "-C", str(self.workspace), *arguments],
            check=True,
            capture_output=True,
        )

    async def test_git_status_log_and_both_diffs(self):
        self.git("init", "-q")
        self.write("src/app.py", "committed\n")
        self.write(".env", "protected\n")
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "Initial commit",
        )
        self.write("src/app.py", "staged\n")
        self.git("add", "src/app.py")
        self.write("src/app.py", "unstaged\n")
        self.write(".env", "hidden change\n")
        self.write("src/new.txt", "untracked\n")
        self.write("node_modules/ignored.txt", "dependency\n")

        status = (await self.tools.call("git_status", {}))["output"]
        self.assertIn("MM src/app.py", status)
        self.assertIn("?? src/new.txt", status)
        self.assertNotIn(".env", status)
        self.assertNotIn("node_modules", status)
        diff = (await self.tools.call("git_diff", {}))["output"]
        self.assertIn("-staged", diff)
        self.assertIn("+unstaged", diff)
        self.assertNotIn("hidden change", diff)
        diff = (await self.tools.call("git_diff", {"staged": True}))["output"]
        self.assertIn("-committed", diff)
        self.assertIn("+staged", diff)
        self.assertIn(
            "Initial commit", (await self.tools.call("git_log", {}))["output"]
        )

        nested = WorkspaceTools(
            workspace=self.workspace / "src", catalog={}, session=MemorySession([])
        )
        self.assertIn("MM app.py", (await nested.call("git_status", {}))["output"])
        self.assertIn("b/app.py", (await nested.call("git_diff", {}))["output"])
        os.link(self.workspace / "src/app.py", self.workspace / "src/alias.py")
        protected = (await nested.call("git_diff", {}))["output"]
        self.assertNotIn("+unstaged", protected)
