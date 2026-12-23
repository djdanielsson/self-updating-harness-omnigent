import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import inspect

from harness2.schema import (
    Conflict,
    NotFound,
    Unauthorized,
    chat_turns,
    chats,
    draft_events,
    learning_budgets,
    session_settings,
)
from harness2.store import Store

EMPTY_CHAT = {"turns": [], "count": 0, "summary": "", "through": 0}


class TranscriptCases:
    def setUp(self):
        self.project = uuid4().hex
        self.store = Store(self.url)
        self.addCleanup(self.store.close)

    def launch(self, name, *, project=None, **kwargs):
        return self.store.new(
            project or self.project, f"{self.project}-{name}", ["test"], **kwargs
        )

    def append(self, grant, prompt, answer):
        self.store.append_turn(
            grant["session_id"], grant["runner_generation"], prompt, answer
        )

    def test_paginates_raw_turns_and_preserves_total_count(self):
        grant = self.launch("pages")
        session_id = grant["session_id"]
        snapshot = self.store.inspect(grant["token"])
        self.assertEqual(self.store.chat(session_id), EMPTY_CHAT)
        with self.assertRaises(NotFound):
            self.store.chat(f"{session_id}-unknown")

        turns = []
        for seq in range(1, 36):
            prompt, answer = f"  Prompt {seq}\nnext line  ", f"Answer {seq}\n雪"
            self.append(grant, prompt, answer)
            turns.append({"seq": seq, "prompt": prompt, "answer": answer})

        for options, expected in (
            ({}, turns[-30:]),
            ({"before": 33, "limit": 4}, turns[28:32]),
            ({"before": 3, "limit": 4}, turns[:2]),
            ({"before": 1}, []),
            ({"limit": 0}, []),
        ):
            with self.subTest(options=options):
                self.assertEqual(
                    self.store.chat(session_id, **options),
                    {**EMPTY_CHAT, "count": 35, "turns": expected},
                )
        self.assertEqual(self.store.inspect(grant["token"]), snapshot)
        self.assertEqual(self.store.show(session_id), snapshot)

    def test_lists_only_chat_sessions_in_project_by_last_update(self):
        old = self.launch("a-old", mode="clean", frozen=True)
        recent = self.launch("z-recent")
        untouched = self.launch("untouched")
        elsewhere = self.launch("other", project=f"{self.project}-other")
        self.assertEqual(self.store.chats(self.project), [])

        first_prompt = " \n First\t prompt   " + "漢" * 80 + "   "
        now = 1_900_000_000_000_000_000
        with patch("harness2.store.time.time_ns", side_effect=range(now, now + 4)):
            self.append(old, first_prompt, "First answer")
            self.append(recent, "Recent prompt", "Recent answer")
            self.append(elsewhere, "Other project's prompt", "Other answer")
            self.assertEqual(
                [row["session_id"] for row in self.store.chats(self.project)],
                [recent["session_id"], old["session_id"]],
            )
            self.append(old, "Keep the first title", "Next answer")

        entries = self.store.chats(self.project)
        self.assertEqual(
            entries[0],
            {
                "session_id": old["session_id"],
                "version": "baseline",
                "mode": "clean",
                "frozen": True,
                "count": 2,
                "through": 0,
                "title": ("First prompt " + "漢" * 80)[:80],
                "updated_at": now // 1_000_000_000,
            },
        )
        self.assertEqual(entries[1]["session_id"], recent["session_id"])
        self.assertEqual(self.store.chat(untouched["session_id"]), EMPTY_CHAT)
        self.assertEqual(
            [row["session_id"] for row in self.store.chats(elsewhere["project"])],
            [elsewhere["session_id"]],
        )

    def test_compaction_retains_raw_turns_across_reopen_and_refresh(self):
        grant = self.launch("compacted")
        session_id, generation = grant["session_id"], grant["runner_generation"]
        for seq in range(1, 4):
            self.append(grant, f"Prompt {seq}", f"Answer {seq}")
        original = self.store.chat(session_id)["turns"]
        self.store.compact_chat(session_id, generation, 2, "First two turns")
        for stale_through in (1, 4):
            with self.assertRaises(Conflict):
                self.store.compact_chat(session_id, generation, stale_through, "Stale")

        self.store.close()
        self.store = Store(self.url)
        self.addCleanup(self.store.close)
        refreshed = self.store.refresh(session_id)
        self.assertEqual(
            self.store.chat(session_id, before=3),
            {
                "turns": original[:2],
                "count": 3,
                "summary": "First two turns",
                "through": 2,
            },
        )
        self.assertEqual(self.store.chat(session_id)["turns"], original)
        self.assertEqual(self.store.chats(self.project)[0]["through"], 2)
        self.append(refreshed, "Prompt 4", "Answer 4")
        self.assertEqual(
            self.store.chat(session_id, limit=2),
            {
                "turns": [
                    original[2],
                    {"seq": 4, "prompt": "Prompt 4", "answer": "Answer 4"},
                ],
                "count": 4,
                "summary": "First two turns",
                "through": 2,
            },
        )

    def test_stale_generations_cannot_mutate_during_rotation(self):
        grant = self.launch("rotated")
        self.append(grant, "Original prompt", "Original answer")
        session_id, generation = grant["session_id"], grant["runner_generation"]
        old_chat = self.store.chat(session_id)
        rotating = Event()
        mutation_ready = Event()
        update_session = self.store._update_session

        def pause_rotation(connection, session, **changes):
            update_session(connection, session, **changes)
            rotating.set()
            self.assertTrue(mutation_ready.wait(5))

        def attempt_stale_append():
            self.assertTrue(rotating.wait(5))
            mutation_ready.set()
            with self.assertRaises(Unauthorized):
                self.append(grant, "Stale prompt", "Stale answer")

        with (
            patch.object(self.store, "_update_session", side_effect=pause_rotation),
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            refreshed = workers.submit(self.store.refresh, session_id)
            stale_append = workers.submit(attempt_stale_append)
            current = refreshed.result(timeout=10)
            stale_append.result(timeout=10)

        with self.assertRaises(Unauthorized):
            self.store.compact_chat(session_id, generation, 1, "Stale summary")
        with self.assertRaises(Unauthorized):
            self.store.clear_chat(session_id, generation)
        self.assertEqual(self.store.chat(session_id), old_chat)

        barrier = Barrier(2)

        def append_current(prompt):
            barrier.wait(timeout=5)
            self.append(current, prompt, "Answer")

        with ThreadPoolExecutor(max_workers=2) as workers:
            list(workers.map(append_current, ("One prompt", "Another prompt")))
        turns = self.store.chat(session_id)["turns"]
        self.assertEqual([turn["seq"] for turn in turns], [1, 2, 3])
        self.assertCountEqual(
            [turn["prompt"] for turn in turns[1:]], ["One prompt", "Another prompt"]
        )

    def test_revoked_current_generation_has_no_chat_write_access(self):
        grant = self.launch("revoked")
        self.append(grant, "Original prompt", "Original answer")
        session_id = grant["session_id"]
        generation = self.store.revoke(session_id)["runner_generation"]
        original = self.store.chat(session_id)

        with self.assertRaises(Unauthorized):
            self.store.append_turn(session_id, generation, "Rejected prompt", "Answer")
        with self.assertRaises(Unauthorized):
            self.store.compact_chat(session_id, generation, 1, "Rejected summary")
        with self.assertRaises(Unauthorized):
            self.store.clear_chat(session_id, generation)
        self.assertEqual(self.store.chat(session_id), original)

    def test_clear_removes_transcript_and_summary_and_keeps_session(self):
        grant = self.launch("clear")
        other = self.launch("other")
        session_id, generation = grant["session_id"], grant["runner_generation"]
        self.append(grant, "Old conversation", "Old answer")
        self.append(other, "Keep me", "Other answer")
        self.store.compact_chat(session_id, generation, 1, "Old summary")
        snapshot = self.store.show(session_id)

        for _ in range(2):
            self.store.clear_chat(session_id, generation)
        self.assertEqual(self.store.chat(session_id), EMPTY_CHAT)
        self.assertEqual(self.store.show(session_id), snapshot)
        self.assertEqual(
            [row["session_id"] for row in self.store.chats(self.project)],
            [other["session_id"]],
        )
        self.append(grant, "New conversation", "New answer")
        self.assertEqual(
            self.store.chat(session_id),
            {
                **EMPTY_CHAT,
                "count": 1,
                "turns": [
                    {"seq": 1, "prompt": "New conversation", "answer": "New answer"}
                ],
            },
        )


class SQLiteTranscriptTests(TranscriptCases, unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.url = f"sqlite:///{Path(directory) / 'store.sqlite'}"
        super().setUp()

    def test_opens_existing_database_with_only_the_0_3_tables(self):
        grant = self.launch("existing")
        session_id = grant["session_id"]
        snapshot = self.store.show(session_id)
        with self.store._engine.begin() as connection:
            chat_turns.drop(connection)
            chats.drop(connection)
            draft_events.drop(connection)
            learning_budgets.drop(connection)
            session_settings.drop(connection)
        self.assertCountEqual(
            inspect(self.store._engine).get_table_names(),
            ["h2_sessions", "h2_versions", "h2_heads", "h2_head_events"],
        )

        self.store.close()
        self.store = Store(self.url)
        self.addCleanup(self.store.close)
        self.assertEqual(self.store.show(session_id), snapshot)
        self.assertEqual(self.store.chat(session_id), EMPTY_CHAT)
        self.assertEqual(self.store.chats(self.project), [])
        self.append(grant, "First chat on this binding", "First answer")
        self.assertEqual(self.store.chat(session_id)["count"], 1)

    def test_restores_version_check_authorization_on_an_older_database(self):
        grant = self.launch("legacy")
        session_id = grant["session_id"]
        digest = self.store.show(session_id)["digest"]
        self.store.save(session_id, "saved", digest)
        with self.store._engine.begin() as connection:
            connection.exec_driver_sql(
                "ALTER TABLE h2_versions DROP COLUMN allowed_checks"
            )
        self.store.close()
        self.store = Store(self.url)
        self.addCleanup(self.store.close)
        self.assertEqual(self.store.versions(self.project)[0]["allowed_checks"], ["test"])
        self.assertEqual(
            self.store.promote(self.project, "saved", 0)["name"], "saved"
        )


@unittest.skipUnless(
    os.environ.get("H2_TEST_DATABASE_URL"),
    "set H2_TEST_DATABASE_URL for PostgreSQL tests",
)
class PostgreSQLTranscriptTests(TranscriptCases, unittest.TestCase):
    @property
    def url(self):
        return os.environ["H2_TEST_DATABASE_URL"]
