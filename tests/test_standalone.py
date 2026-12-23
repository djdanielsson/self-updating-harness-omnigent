"""Model and thinking-level resolution for direct `h2 run` invocations."""

import argparse
import unittest
from unittest.mock import Mock

from harness2.standalone import model_selection


def arguments(resume=None, model=None, reasoning_effort=None) -> argparse.Namespace:
    return argparse.Namespace(
        resume=resume, model=model, reasoning_effort=reasoning_effort
    )


def saved_selection(store, settings):
    store.model_settings.return_value = settings
    return store


class ModelSelectionTests(unittest.TestCase):
    def select(self, args, settings=None, environ=None):
        store = saved_selection(Mock(), settings)
        return model_selection(args, store, {"session_id": "session"}, environ=environ)

    def test_a_resumed_conversation_keeps_its_model_and_thinking_level(self):
        args = arguments(resume="session")
        self.assertEqual(
            self.select(args, {"model": "saved-model", "reasoning_effort": "low"}),
            ("saved-model", "low"),
        )

    def test_explicit_command_line_values_win_over_the_saved_selection(self):
        args = arguments(resume="session", model="cli-model", reasoning_effort="high")
        self.assertEqual(
            self.select(args, {"model": "saved-model", "reasoning_effort": "low"}),
            ("cli-model", "high"),
        )

    def test_environment_is_the_last_fallback(self):
        args = arguments()
        environ = {"H2_MODEL": "env-model", "H2_REASONING_EFFORT": "medium"}
        self.assertEqual(
            self.select(args, environ=environ), ("env-model", "medium")
        )
        self.assertEqual(
            self.select(arguments(model="cli-model"), environ=environ)[0], "cli-model"
        )

    def test_a_saved_level_the_model_no_longer_supports_is_dropped(self):
        args = arguments(resume="session")
        environ = {"H2_MODEL_EFFORTS": '["low", "medium"]'}
        self.assertEqual(
            self.select(
                args,
                {"model": "saved-model", "reasoning_effort": "xhigh"},
                environ,
            ),
            ("saved-model", None),
        )

    def test_a_fresh_session_does_not_read_saved_settings(self):
        store = saved_selection(Mock(), {"model": "saved-model"})
        model_selection(arguments(), store, {"session_id": "session"}, environ={})
        store.model_settings.assert_not_called()
