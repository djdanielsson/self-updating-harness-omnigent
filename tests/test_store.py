import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import select

from harness2.engine import plan
from harness2.schema import (
    Conflict,
    NotFound,
    Unauthorized,
    head_events,
    learning_state,
    sessions,
)
from harness2.store import Store

CHECK = "invoice.contract"
PATH = "packages/money/types.py"


def add_check(base, name="verify-money"):
    return {
        "schema": 1,
        "base": base,
        "add_rules": [
            {
                "id": name,
                "when": {"changed_paths": ["packages/money/**"]},
                "before": "finish",
                "actions": [{"check": CHECK}],
                "on_failure": {
                    "return_to": "repair",
                    "max_retries": 1,
                    "exhausted": "report_blocked",
                },
            }
        ],
    }


class StoreCases:
    def setUp(self):
        self.prefix = uuid4().hex
        self.project = self.prefix + "/billing"
        self.store = Store(self.url)
        self.addCleanup(self.store.close)

    def launch(self, name, **kwargs):
        return self.store.new(self.project, self.prefix + "-" + name, [CHECK], **kwargs)

    def test_clean_project_and_saved_versions(self):
        source = self.launch("source", mode="clean")
        draft = self.store.propose(source["token"], add_check(source["digest"]))
        saved = self.store.save(source["session_id"], "v1", draft["digest"])
        self.assertEqual(self.store.head(self.project)["name"], "baseline")
        prior = self.launch("prior")
        head = self.store.promote(self.project, "v1", 0)
        project = self.launch("project")
        clean = self.launch("clean", mode="clean", frozen=True)
        exact = self.launch("exact", mode="saved", version=saved["digest"])

        self.assertEqual(head["generation"], 1)
        self.assertEqual(project["digest"], saved["digest"])
        self.assertEqual(exact["version"], "v1")
        self.assertEqual(project["base_spec"], project["spec"])
        self.assertEqual(plan(project["spec"], [PATH], {CHECK}), [CHECK])
        self.assertEqual(plan(clean["spec"], [PATH], {CHECK}), [])
        self.assertEqual(
            self.store.show(prior["session_id"])["digest"], source["digest"]
        )
        with self.assertRaises(Conflict):
            self.store.propose(clean["token"], add_check(clean["digest"]))
        with self.assertRaises(ValueError):
            self.store.new(self.project, self.prefix + "-invalid-catalog", [])
        with self.assertRaises(NotFound):
            self.store.new(
                self.prefix + "/other",
                self.prefix + "-wrong-version",
                [CHECK],
                "saved",
                "v1",
            )
        with self.assertRaises(Conflict):
            self.store.new(self.prefix + "/elsewhere", prior["session_id"], [CHECK])

        project_draft = self.store.propose(
            project["token"], add_check(project["digest"], "more-checks")
        )
        self.assertNotEqual(project_draft["digest"], exact["digest"])
        self.assertEqual(self.store.inspect(exact["token"])["digest"], saved["digest"])
        self.store.promote(self.project, "baseline", 1)
        self.assertEqual(self.launch("future")["version"], "baseline")
        self.assertEqual(self.store.show(project["session_id"])["version"], "v1")

    def test_save_retry_is_immutable_and_verifies_reviewed_draft(self):
        source = self.launch("source")
        draft = self.store.propose(source["token"], add_check(source["digest"]))
        with self.assertRaises(Conflict):
            self.store.save(source["session_id"], "v1", source["digest"])
        for name in ("baseline", draft["digest"]):
            with self.assertRaises(ValueError):
                self.store.save(source["session_id"], name, draft["digest"])
        saved = self.store.save(source["session_id"], "v1", draft["digest"])
        self.assertEqual(saved["parent"], "baseline")
        self.assertEqual(saved["parent_digest"], source["digest"])
        self.store.revert(source["token"], draft["digest"])
        self.assertEqual(
            self.store.save(source["session_id"], "v1", draft["digest"]), saved
        )
        with self.assertRaises(Conflict):
            self.store.save(source["session_id"], "v1", source["digest"])
        saved["spec"]["rules"].clear()
        self.assertEqual(len(self.store.versions(self.project)[0]["spec"]["rules"]), 1)

    def test_revert_checks_digest_and_does_not_replenish_budget(self):
        source = self.launch("source")
        with self.assertRaises(Conflict):
            self.store.revert(source["token"], source["digest"])
        draft = self.store.propose(source["token"], add_check(source["digest"]))
        with self.assertRaises(Conflict):
            self.store.propose(
                source["token"], add_check(source["digest"], "stale-source")
            )
        with self.assertRaises(Conflict):
            self.store.revert(source["token"], source["digest"])
        reverted = self.store.revert(source["token"], draft["digest"])
        self.assertEqual(reverted["draft_sequence"], 2)
        self.assertEqual(reverted["digest"], source["digest"])
        second = self.store.propose(
            source["token"], add_check(reverted["digest"], "new-check")
        )
        with self.assertRaises(Conflict):
            self.store.propose(
                source["token"], add_check(second["digest"], "over-limit")
            )
        self.assertEqual(
            self.store.inspect(source["token"])["digest"], second["digest"]
        )

    def test_recovery_rotation_revoke_and_expiry(self):
        source = self.launch("resume")
        draft = self.store.propose(source["token"], add_check(source["digest"]))
        with self.store._engine.connect() as connection:
            hashed = connection.scalar(
                select(sessions.c.token_hash).where(
                    sessions.c.session_id == source["session_id"]
                )
            )
        self.assertIsNotNone(hashed)
        self.assertNotEqual(hashed, source["token"])

        self.store.close()
        reopened = Store(self.url)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.show(source["session_id"]), draft)
        self.assertNotIn("token", reopened.inspect(source["token"]))
        new_runner = reopened.refresh(source["session_id"])
        self.assertEqual(new_runner["digest"], draft["digest"])
        self.assertEqual(
            new_runner["runner_generation"], source["runner_generation"] + 1
        )
        for invalid in (source["token"], source["session_id"]):
            with self.assertRaises(Unauthorized):
                reopened.revert(invalid, draft["digest"])
        with (
            patch(
                "harness2.store.time.time", return_value=new_runner["grant_expires_at"]
            ),
            self.assertRaises(Unauthorized),
        ):
            reopened.inspect(new_runner["token"])
        revoked = reopened.revoke(source["session_id"])
        self.assertIsNone(revoked["grant_expires_at"])
        self.assertEqual(reopened.revoke(source["session_id"]), revoked)
        with self.assertRaises(Unauthorized):
            reopened.inspect(new_runner["token"])

    def test_concurrent_patches_and_promotions_have_one_winner(self):
        source = self.launch("source")

        def race(actions):
            barrier = Barrier(2)

            def invoke(action):
                barrier.wait(timeout=5)
                try:
                    return action()
                except Conflict:
                    return None

            with ThreadPoolExecutor(max_workers=2) as workers:
                return [
                    outcome
                    for outcome in workers.map(invoke, actions)
                    if outcome is not None
                ]

        actions = [
            lambda: self.store.propose(
                source["token"], add_check(source["digest"], "proposal-a")
            ),
            lambda: self.store.propose(
                source["token"], add_check(source["digest"], "proposal-b")
            ),
        ]
        drafts = race(actions)
        self.assertEqual(len(drafts), 1)
        for name in ("v1", "v2"):
            self.store.save(source["session_id"], name, drafts[0]["digest"])
        actions = [
            lambda: self.store.promote(self.project, "v1", 0),
            lambda: self.store.promote(self.project, "v2", 0),
        ]
        winners = race(actions)
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.store.head(self.project), winners[0])
        self.assertEqual(len(self.store.versions(self.project)), 2)
        restored = self.store.promote(self.project, "baseline", 1)
        self.assertEqual(restored["generation"], 2)
        with self.assertRaises(Conflict):
            self.store.promote(self.project, winners[0]["name"], 0)
        with self.store._engine.connect() as connection:
            events = list(
                connection.execute(
                    select(head_events)
                    .where(head_events.c.project == self.project)
                    .order_by(head_events.c.generation)
                ).mappings()
            )
        self.assertEqual(
            [event["name"] for event in events], [winners[0]["name"], "baseline"]
        )

    def test_model_settings_roundtrip_and_fork(self):
        source = self.launch("settings")
        session = source["session_id"]
        self.assertIsNone(self.store.model_settings(session))
        self.store.set_model_settings(session, "model-a", "high")
        self.assertEqual(
            self.store.model_settings(session),
            {"model": "model-a", "reasoning_effort": "high"},
        )
        self.store.set_model_settings(session, "model-b")
        self.assertEqual(
            self.store.model_settings(session),
            {"model": "model-b", "reasoning_effort": None},
        )
        for model, effort in (
            ("", None),
            ("m" * 257, None),
            ("ok", "e" * 17),
            ("ok", "bogus"),
        ):
            with self.subTest(model=model, effort=effort), self.assertRaises(ValueError):
                self.store.set_model_settings(session, model, effort)
        with self.assertRaises(NotFound):
            self.store.set_model_settings(self.prefix + "-missing", "model-a")
        branch = self.store.fork_chat(session, self.prefix + "-settings-branch")
        self.assertEqual(
            self.store.model_settings(branch["session_id"]),
            {"model": "model-b", "reasoning_effort": None},
        )
        self.assertIsNone(self.store.model_settings(self.prefix + "-absent"))


class LearningStateTests(unittest.TestCase):
    def test_saved_usage_gains_scopes_added_since_it_was_written(self):
        state = learning_state({"accepted_patches": 2, "usage": {"total": 2}})
        current = learning_state({"accepted_patches": 2})["usage"]
        self.assertEqual(state["usage"]["total"], 2)
        self.assertEqual(set(state["usage"]), set(current))
        self.assertEqual(state["usage"]["policy"], 0)


class SQLiteStoreTests(StoreCases, unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.url = f"sqlite:///{Path(directory) / 'store.sqlite'}"
        super().setUp()

    def test_memory_only_urls_are_rejected(self):
        for url in (
            "sqlite://",
            "sqlite:///:memory:",
            "sqlite:///file:test?mode=memory&uri=true",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                Store(url)


@unittest.skipUnless(
    os.environ.get("H2_TEST_DATABASE_URL"),
    "set H2_TEST_DATABASE_URL for PostgreSQL tests",
)
class PostgreSQLStoreTests(StoreCases, unittest.TestCase):
    @property
    def url(self):
        return os.environ["H2_TEST_DATABASE_URL"]
