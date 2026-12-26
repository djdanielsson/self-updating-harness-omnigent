import errno
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from harness2 import engine

CHECKS = {"web.money_contract", "worker.invoice_contract"}
EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "billing"


def rule(rule_id="verify-money-contract", patterns=None, checks=None, retries=1):
    return {
        "id": rule_id,
        "when": {
            "changed_paths": ["packages/money/**"] if patterns is None else patterns
        },
        "before": "finish",
        "actions": [
            {"check": name} for name in (sorted(CHECKS) if checks is None else checks)
        ],
        "on_failure": {
            "return_to": "repair",
            "max_retries": retries,
            "exhausted": "report_blocked",
        },
    }


def spec(*rules):
    return {"schema": 1, "rules": list(rules)}


def proposal(base, *rules):
    return {"schema": 1, "base": engine.digest(base), "add_rules": list(rules)}


class RuleValidationTests(unittest.TestCase):
    def test_baseline_digest_and_fresh_instances(self):
        clean = engine.baseline()
        self.assertEqual(clean, spec())
        self.assertEqual(
            engine.digest(clean), engine.digest({"rules": [], "schema": 1})
        )
        self.assertEqual(
            engine.digest(clean),
            "eddea67acf2e88a95d1d54a3578aa0784c438709e9154a2d6bfd62cd85da9a62",
        )
        clean["rules"].append(rule())
        self.assertEqual(engine.baseline(), spec())
        self.assertEqual(
            engine.plan(engine.baseline(), ["packages/money/contract.py"], CHECKS), []
        )

    def test_patch_append_and_independent_copy(self):
        base = spec(rule("existing-rule"))
        update = proposal(base, rule())
        updated = engine.apply_patch(base, update, CHECKS)
        self.assertEqual(updated, spec(rule("existing-rule"), rule()))
        update["add_rules"][0]["when"]["changed_paths"].clear()
        updated["rules"][0]["actions"].clear()
        self.assertEqual(base, spec(rule("existing-rule")))
        self.assertEqual(updated["rules"][1], rule())

    def test_invalid_patches_are_rejected_atomically(self):
        base = spec(rule())
        cases = {
            "stale": proposal(engine.baseline(), rule("new-rule")),
            "duplicate id": proposal(base, rule()),
            "no additions": proposal(base),
            "too many additions": proposal(
                base, *[rule(f"rule-{n}") for n in range(9)]
            ),
            "removal": proposal(base, rule("new-rule"))
            | {"remove_rules": ["verify-money-contract"]},
            "unknown schema": proposal(base, rule("new-rule")) | {"schema": True},
            "non-digest base": proposal(base, rule("new-rule")) | {"base": "v3"},
        }
        for label, update in cases.items():
            with self.subTest(label=label), self.assertRaises(ValueError):
                engine.apply_patch(base, update, CHECKS)
        self.assertEqual(base, spec(rule()))

    def test_strict_rule_validation(self):
        cases = {
            "unknown action": rule() | {"actions": [{"run": "true"}]},
            "unknown check": rule(checks=["unregistered"]),
            "duplicate action": rule(checks=["web.money_contract"] * 2),
            "extra field": rule() | {"run": "true"},
            "wrong stage": rule() | {"before": "start"},
            "boolean retry cap": rule(retries=True),
            "retry count": rule(retries=2),
            "ignorable failure": rule()
            | {
                "on_failure": {
                    "return_to": "repair",
                    "max_retries": 1,
                    "exhausted": "ignore",
                }
            },
            "invalid rule ID": rule("Bad-Id"),
            "no action": rule(checks=[]),
            "no pattern": rule(patterns=[]),
            "duplicate pattern": rule(patterns=["app/**"] * 2),
        }
        for label, invalid_rule in cases.items():
            with self.subTest(label=label), self.assertRaises(ValueError):
                engine.plan(spec(invalid_rule), [], CHECKS)

    def test_rejects_invalid_globs_and_paths(self):
        for pattern in (
            "",
            "/app/**",
            "app/../**",
            "app//**",
            "app/",
            "./app",
            "app/**.py",
            "app/***",
            "a/[b]",
            "C:/app/**",
            "a\\b",
            "a/\n",
            "a/\0",
            "a/\ud800",
            "a" * 257,
        ):
            with self.subTest(pattern=pattern), self.assertRaises(ValueError):
                engine.validate_spec(spec(rule(patterns=[pattern])), CHECKS)
        for path in ("", "../a", "a//b", "/a", "a/\0", "a/\ud800"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                engine.plan(spec(rule()), [path], CHECKS)

    def test_overlapping_rules_require_consistent_retries(self):
        with self.assertRaisesRegex(ValueError, "conflicting retry limits"):
            engine.apply_patch(
                spec(), proposal(spec(), rule(), rule("new-rule", retries=0)), CHECKS
            )

    def test_spec_and_plan_bounds(self):
        with self.assertRaises(ValueError):
            engine.validate_spec(spec(*[rule(f"rule-{n}") for n in range(33)]), CHECKS)
        names = [f"check-{n}" for n in range(33)]
        rules = [
            rule(f"rule-{n}", checks=names[start : start + 8])
            for n, start in enumerate(range(0, 33, 8))
        ]
        with self.assertRaisesRegex(ValueError, "at most 32 distinct checks"):
            engine.validate_spec(spec(*rules), set(names))


class PlanTests(unittest.TestCase):
    def test_matching_rules_union_and_order(self):
        names = CHECKS | {"lint"}
        current = spec(
            rule(checks=["worker.invoice_contract", "web.money_contract"]),
            rule(
                "second",
                patterns=["*.css", "packages/**/index.py"],
                checks=["web.money_contract", "lint"],
            ),
        )
        self.assertEqual(engine.plan(current, ["other/a.css", "README.md"], names), [])
        self.assertEqual(engine.plan(current, ["packages/moneys/index.js"], names), [])
        self.assertEqual(
            engine.plan(current, ["site.css"], names), ["web.money_contract", "lint"]
        )
        for paths in (
            ["packages/money/index.py"],
            ["packages/money/src/index.py"],
            ["site.css", "packages/money/src.py"],
        ):
            self.assertEqual(
                engine.plan(current, paths, names),
                ["worker.invoice_contract", "web.money_contract", "lint"],
            )

    def test_globstar_zero_or_many_components_and_single_character(self):
        current = spec(rule(patterns=["**/src/**/?.py"], checks=["web.money_contract"]))
        for path in ("src/a.py", "a/src/b/src/c/d.py", "a/src/b/\n.py", "src/é.py"):
            with self.subTest(path=path):
                self.assertEqual(
                    engine.plan(current, [path], CHECKS), ["web.money_contract"]
                )
        for path in ("src/ab.py", "source/a.py", "SRC/a.py", "src/a.PY"):
            with self.subTest(path=path):
                self.assertEqual(engine.plan(current, [path], CHECKS), [])


class CheckRunnerTests(unittest.TestCase):
    def test_receipts_exit_status_and_minimal_environment(self):
        with TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            catalog = {
                "fixture.passing": [
                    sys.executable,
                    "-c",
                    (
                        "import os, sys; from pathlib import Path; "
                        "assert 'H2_TEST_TOKEN' not in os.environ; "
                        "Path('literal.txt').write_text(sys.argv[1])"
                    ),
                    "; touch unexpected.txt",
                ],
                "fixture.failing": [sys.executable, "-c", "raise SystemExit(3)"],
                "fixture.missing": [str(workspace / "missing")],
            }
            with patch.dict(os.environ, {"H2_TEST_TOKEN": "not-passed"}):
                receipts = engine.run_checks(list(catalog), catalog, workspace)
            self.assertEqual(
                receipts,
                [
                    {"name": "fixture.passing", "ok": True, "exit_code": 0},
                    {"name": "fixture.failing", "ok": False, "exit_code": 3},
                    {"name": "fixture.missing", "ok": False, "exit_code": None},
                ],
            )
            self.assertEqual(
                (workspace / "literal.txt").read_text(), "; touch unexpected.txt"
            )
            self.assertFalse((workspace / "unexpected.txt").exists())

    def test_timeout_returns_failed_receipt(self):
        with (
            TemporaryDirectory() as temporary,
            patch.object(engine, "CHECK_TIMEOUT", 0.05),
        ):
            workspace = Path(temporary)
            catalog = {
                "bounded.check": [sys.executable, "-c", "import time; time.sleep(60)"]
            }
            self.assertEqual(
                engine.run_checks(list(catalog), catalog, workspace),
                [
                    {"name": "bounded.check", "ok": False, "exit_code": None},
                ],
            )

    def test_check_settings_configure_timeout_and_environment(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / "workspace"
            workspace.mkdir()
            config = root / "config.toml"
            config.write_text(
                "[checks]\ntimeout = 0.05\nplan_timeout = 2\n"
                '[checks.env]\nH2_TEST_MARKER = "configured"\n',
                encoding="utf-8",
            )
            catalog = {
                "fixture.environment": [
                    sys.executable,
                    "-c",
                    (
                        "import os; print(os.environ.get('H2_TEST_MARKER')); "
                        "print(os.environ.get('HOME')); "
                        "print(os.environ.get('H2_TEST_TOKEN'))"
                    ),
                ],
                "fixture.sleep": [
                    sys.executable,
                    "-c",
                    "import time; time.sleep(5)",
                ],
            }
            environ = {
                "H2_CONFIG": str(config),
                "HOME": "/tmp/harness2-test-home",
                "H2_TEST_TOKEN": "secret",
            }
            with patch.dict(os.environ, environ, clear=True):
                receipts = engine.run_checks(
                    ["fixture.environment"], catalog, workspace, include_output=True
                )
                output = receipts[0].pop("output")
                self.assertIn("configured", output)
                self.assertIn("/tmp/harness2-test-home", output)
                self.assertNotIn("secret", output)
                self.assertEqual(
                    receipts,
                    [{"name": "fixture.environment", "ok": True, "exit_code": 0}],
                )
                self.assertEqual(
                    engine.run_checks(["fixture.sleep"], catalog, workspace),
                    [{"name": "fixture.sleep", "ok": False, "exit_code": None}],
                )

    def test_invalid_check_config_is_reported(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / "workspace"
            workspace.mkdir()
            config = root / "config.toml"
            cases = (
                ("[checks]\ntimeout = 0\n", "checks.timeout"),
                ("[checks]\nplan_timeout = true\n", "checks.plan_timeout"),
                ("[checks]\nenv = 1\n", "must be a table"),
                ('[checks.env]\n"BAD NAME" = "x"\n', "invalid environment"),
                ("[other]\nvalue = 1\n", "Expected optional"),
            )
            for content, message in cases:
                with self.subTest(content=content):
                    config.write_text(content, encoding="utf-8")
                    with (
                        patch.dict(os.environ, {"H2_CONFIG": str(config)}, clear=True),
                        self.assertRaisesRegex(ValueError, message),
                    ):
                        engine.run_checks([], {}, workspace)
            with (
                patch.dict(os.environ, {"H2_CHECK_TIMEOUT": "0"}, clear=True),
                self.assertRaisesRegex(ValueError, "H2_CHECK_TIMEOUT"),
            ):
                engine.run_checks([], {}, workspace)

    def test_whole_plan_validates_before_any_execution(self):
        with (
            TemporaryDirectory() as temporary,
            patch.object(engine, "_run_check") as execute,
        ):
            workspace = Path(temporary)
            catalog = {"fixture.valid": [sys.executable]}
            with self.assertRaisesRegex(ValueError, "unknown check"):
                engine.run_checks(
                    ["fixture.valid", "fixture.unknown"], catalog, workspace
                )
            execute.assert_not_called()
        for command in ("python", [], [""], ["python", False], ["python\0"]):
            with self.subTest(command=command), self.assertRaises(ValueError):
                engine.validate_catalog({"fixture.invalid": command})


@unittest.skipUnless(shutil.which("git"), "Git is required for workspace status tests")
class GitPathsTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        self.git("init", "-q")

    def git(self, *command):
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "commit.gpgSign=false",
                *command,
            ],
            cwd=self.workspace,
            check=True,
            timeout=10,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def test_staged_unstaged_untracked_ignored_and_renamed_paths(self):
        (self.workspace / "dir").mkdir()
        for name in ("dir/original.txt", "removed.txt", "modified.txt", "staged.txt"):
            (self.workspace / name).write_text(name)
        (self.workspace / ".gitignore").write_text("ignored.txt\n")
        self.git("add", ".")
        self.git("commit", "-qm", "Initial fixture")
        self.assertEqual(engine.changed_paths(self.workspace), [])
        self.git("mv", "dir/original.txt", "dir/renamed.txt")
        (self.workspace / "removed.txt").unlink()
        (self.workspace / "modified.txt").write_text("unstaged")
        (self.workspace / "staged.txt").write_text("staged")
        self.git("add", "staged.txt")
        (self.workspace / "dir/new é\tfile.txt").write_text("new")
        (self.workspace / "ignored.txt").write_text("ignored")
        with patch.dict(os.environ, {"GIT_DIR": "/nonexistent"}):
            result = engine.changed_paths(self.workspace / "dir")
        self.assertEqual(
            result,
            [
                "dir/new é\tfile.txt",
                "dir/original.txt",
                "dir/renamed.txt",
                "modified.txt",
                "removed.txt",
                "staged.txt",
            ],
        )

    @unittest.skipUnless(os.name == "posix", "Requires byte-oriented POSIX paths")
    def test_non_utf8_path_rejected_clearly(self):
        name = os.fsencode(self.workspace) + b"/invalid-\xff.txt"
        try:
            with open(name, "wb"):
                pass
        except OSError as exc:
            if exc.errno in (errno.EINVAL, errno.EILSEQ):
                self.skipTest("Workspace filesystem rejects non-UTF-8 names")
            raise
        with self.assertRaisesRegex(ValueError, "valid UTF-8"):
            engine.changed_paths(self.workspace)

    @unittest.skipUnless(shutil.which("python3"), "The billing catalog uses python3")
    def test_billing_fixture_detects_worker_only_regression(self):
        shutil.copytree(EXAMPLE, self.workspace, dirs_exist_ok=True)
        self.git("add", ".")
        self.git("commit", "-qm", "Billing fixture")
        catalog = json.loads((self.workspace / "checks.json").read_text())
        update = json.loads((self.workspace / "patch.json").read_text())
        current = engine.apply_patch(engine.baseline(), update, set(catalog))
        self.assertEqual(
            engine.plan(current, engine.changed_paths(self.workspace), set(catalog)), []
        )
        money = self.workspace / "packages/money/__init__.py"
        original = money.read_text()
        money.write_text(
            original.replace(
                '"amount_minor": amount_minor', '"amount_minor": str(amount_minor)'
            )
        )
        names = engine.plan(current, engine.changed_paths(self.workspace), set(catalog))
        self.assertEqual(names, ["web.money_contract", "worker.invoice_contract"])
        self.assertEqual(
            [
                receipt["ok"]
                for receipt in engine.run_checks(names, catalog, self.workspace)
            ],
            [True, False],
        )
        money.write_text(original + "\n# Keep the serialized amount in minor units.\n")
        self.assertTrue(
            all(
                receipt["ok"]
                for receipt in engine.run_checks(names, catalog, self.workspace)
            )
        )


if __name__ == "__main__":
    unittest.main()
