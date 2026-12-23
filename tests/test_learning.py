import json
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from harness2 import engine
from harness2.learning import evaluate_fixtures
from harness2.sessions import MemorySession
from harness2.store import Conflict, Store

CHECK = "lint.python"
SKILL = {"id": "project-style", "guidance": "Keep existing public APIs stable."}
WORKFLOW = {
    "id": "lint-changes",
    "description": "Run the Python lint check.",
    "actions": [{"check": CHECK}],
}
HOOK = {
    "id": "lint-edits",
    "tool": "edit_file",
    "phase": "after",
    "when": {"changed_paths": ["src/**"]},
    "actions": [{"check": CHECK}],
}


def proposal(snapshot, **fields):
    return {"schema": 1, "base": snapshot["digest"], **fields}


class LearningEngineTests(unittest.TestCase):
    def test_components_are_validated_and_resolved(self):
        clean = engine.baseline()
        patch = proposal(
            {"digest": engine.digest(clean)},
            add_skills=[SKILL],
            add_workflows=[WORKFLOW],
            add_hooks=[HOOK],
        )
        learned = engine.apply_patch(clean, patch, {CHECK})
        self.assertEqual(
            engine.skill_guidance(learned, SKILL["id"], {CHECK}), SKILL["guidance"]
        )
        self.assertEqual(
            engine.workflow_plan(learned, WORKFLOW["id"], {CHECK}), [CHECK]
        )
        for phase, paths, expected in (
            ("after", ["src/module.py"], [CHECK]),
            ("after", ["docs/guide.md"], []),
            ("before", ["src/module.py"], []),
        ):
            self.assertEqual(
                engine.hook_plan(learned, "edit_file", phase, paths, {CHECK}), expected
            )
        with self.assertRaisesRegex(ValueError, "unknown workflow"):
            engine.workflow_plan(learned, "missing", {CHECK})
        for invalid in (
            {"add_workflows": [WORKFLOW | {"actions": [{"command": "echo unsafe"}]}]},
            {"add_workflows": [WORKFLOW | {"actions": [{"check": "unknown"}]}]},
            {"add_hooks": [HOOK | {"tool": "propose_patch"}]},
            {"add_hooks": [HOOK | {"phase": "always"}]},
            {"add_hooks": [HOOK | {"when": {"changed_paths": ["../**"]}}]},
            {"add_skills": [SKILL, SKILL]},
            {"add_skills": [SKILL | {"guidance": "\x00"}]},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                engine.apply_patch(
                    clean,
                    proposal({"digest": engine.digest(clean)}, **invalid),
                    {CHECK},
                )

    def test_scoped_budget_spends_once_per_touched_scope(self):
        session = MemorySession(
            [CHECK], learning_budget={"total": 3, "skills": 1, "hooks": 0}
        )
        clean = session.inspect()
        with self.assertRaisesRegex(ValueError, "hooks"):
            session.propose(proposal(clean, add_hooks=[HOOK], add_skills=[SKILL]))
        self.assertEqual(session.inspect(), clean)
        learned = session.propose(
            proposal(clean, add_skills=[SKILL], add_workflows=[WORKFLOW])
        )
        self.assertEqual(learned["accepted_patches"], 1)
        self.assertEqual(
            learned["learning_usage"],
            {
                "total": 1,
                "rules": 0,
                "policy": 0,
                "skills": 1,
                "workflows": 1,
                "hooks": 0,
            },
        )
        reverted = session.revert(learned["digest"])
        self.assertEqual(reverted["digest"], clean["digest"])
        with self.assertRaisesRegex(ValueError, "skills"):
            session.propose(proposal(reverted, add_skills=[SKILL]))
        self.assertEqual(session.inspect()["learning_usage"], learned["learning_usage"])

    def test_fixtures_report_improvements_and_regressions(self):
        parent = engine.baseline()
        candidate = parent | {"workflows": [WORKFLOW], "hooks": [HOOK]}
        fixtures = [
            {
                "name": "workflow runs lint",
                "kind": "positive",
                "checks": [CHECK],
                "target": "workflow",
                "id": WORKFLOW["id"],
            },
            {
                "name": "documentation avoids lint",
                "kind": "negative",
                "checks": [CHECK],
                "target": "after",
                "id": "edit_file",
                "changed_paths": ["docs/guide.md"],
            },
            {
                "name": "source avoids lint",
                "kind": "negative",
                "checks": [CHECK],
                "target": "after",
                "id": "edit_file",
                "changed_paths": ["src/main.py"],
            },
        ]
        report = evaluate_fixtures(parent, candidate, fixtures, {CHECK})
        self.assertFalse(report["passed"])
        self.assertEqual(report["improvements"], ["workflow runs lint"])
        self.assertEqual(report["regressions"], ["source avoids lint"])
        self.assertEqual(report["fixtures"][0]["parent"]["missing"], [CHECK])
        self.assertEqual(report["fixtures"][2]["candidate"]["forbidden"], [CHECK])


class LearningStoreTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.url = f"sqlite:///{Path(root) / 'state.sqlite3'}"
        self.store = Store(self.url)
        self.addCleanup(self.store.close)

    def test_chat_fork_keeps_draft_budget_and_full_transcript(self):
        source = self.store.new(
            "project", "source", [CHECK], learning_budget={"total": 3, "skills": 1}
        )
        self.store.append_turn("source", 1, "first prompt", "first reply")
        self.store.append_turn("source", 1, "second prompt", "second reply")
        self.store.compact_chat("source", 1, 1, "first exchange summary")
        self.store.rename_chat("source", 1, "Custom title")
        learned = self.store.propose(
            source["token"], proposal(source, add_skills=[SKILL])
        )
        self.store.close()
        fork = self.store.fork_chat("source", "fork")
        self.assertEqual(self.store.chat("source"), self.store.chat("fork"))
        self.assertEqual(self.store.chats("project")[0]["title"], "Custom title")
        for field in (
            "spec",
            "base_spec",
            "version",
            "learning_usage",
            "learning_budget",
        ):
            self.assertEqual(fork[field], learned[field])
        self.assertNotEqual(fork["token"], source["token"])
        reverted = self.store.revert(fork["token"], fork["digest"])
        self.assertEqual(reverted["digest"], source["digest"])
        with self.assertRaisesRegex(Conflict, "skills"):
            self.store.propose(fork["token"], proposal(reverted, add_skills=[SKILL]))
        self.assertEqual(
            self.store.inspect(source["token"])["digest"], learned["digest"]
        )
        self.assertEqual(
            [row["kind"] for row in self.store.draft_history("fork")],
            ["proposal", "revert"],
        )
        self.assertEqual(
            [row["kind"] for row in self.store.draft_history("source")], ["proposal"]
        )
        with self.assertRaises(Conflict):
            self.store.fork_chat("source", "fork")

    def test_version_branch_round_trip_and_rollback(self):
        source = self.store.new("source-project", "initial", [CHECK])
        first = self.store.propose(
            source["token"], proposal(source, add_skills=[SKILL])
        )
        self.store.save("initial", "v1", first["digest"])
        self.store.promote("source-project", "v1", 0)
        branch = self.store.fork("source-project", "branch", "v1", [CHECK])
        second = self.store.propose(
            branch["token"], proposal(branch, add_workflows=[WORKFLOW])
        )
        saved = self.store.save("branch", "v2", second["digest"])
        self.assertEqual(saved["parent"], "v1")
        self.assertEqual(self.store.head("source-project")["name"], "v1")
        bundle = self.store.export_version("source-project", "v2", {CHECK})
        self.assertEqual([row["name"] for row in bundle["versions"]], ["v1", "v2"])
        portable = json.loads(json.dumps(bundle))
        for corrupt in (
            deepcopy(portable) | {"schema": True},
            {"schema": 1, "versions": [portable["versions"][1]]},
        ):
            with self.assertRaises(ValueError):
                self.store.import_version("destination", "imported", corrupt, {CHECK})
        with self.assertRaisesRegex(ValueError, "unknown check"):
            self.store.import_version("destination", "imported", portable, set())
        self.assertEqual(self.store.versions("destination"), [])
        imported = self.store.import_version(
            "destination", "imported", portable, {CHECK}
        )
        self.assertEqual(
            imported,
            self.store.import_version("destination", "imported", portable, {CHECK}),
        )
        self.assertEqual(imported["digest"], saved["digest"])
        report = self.store.evaluate(
            "destination",
            "imported",
            [
                {
                    "name": "lint workflow",
                    "kind": "positive",
                    "target": "workflow",
                    "id": WORKFLOW["id"],
                    "checks": [CHECK],
                }
            ],
            {CHECK},
        )
        self.assertEqual((report["parent_passed"], report["candidate_passed"]), (0, 1))
        self.store.promote("destination", "v1", 0)
        self.store.promote("destination", "imported", 1)
        rolled_back = self.store.rollback("destination", 2)
        self.assertEqual((rolled_back["name"], rolled_back["generation"]), ("v1", 3))
        with self.assertRaises(Conflict):
            self.store.rollback("destination", 2)
        history = self.store.history("destination")
        self.assertEqual(
            [row["name"] for row in history["events"]], ["v1", "imported", "v1"]
        )
        self.assertEqual(
            {row["name"]: row["parent"] for row in history["versions"]},
            {
                "v1": "baseline",
                "imported": "v1",
            },
        )
