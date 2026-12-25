"""Configuration resolution for direct Harness² invocations."""

import argparse
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from harness2.cli import make_parser
from harness2.standalone import model_selection, workspace_settings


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
        self.assertEqual(self.select(args, environ=environ), ("env-model", "medium"))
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


class ResponseBudgetTests(unittest.TestCase):
    def test_standalone_uses_config_and_preserves_override_precedence(self):
        with tempfile.TemporaryDirectory() as root:
            config = Path(root) / "harness2" / "config.toml"
            config.parent.mkdir()
            config.write_text("[runtime]\n", encoding="utf-8")
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": root}, clear=True):
                args = make_parser().parse_args(["tui", "--workspace", root])
                workspace_settings(args)
                self.assertIsNone(args.max_turns)

                config.write_text("[runtime]\nmax_turns = 100\n", encoding="utf-8")
                for command in (["run", "Inspect this project"], ["tui"]):
                    parser = make_parser()
                    args = parser.parse_args(command + ["--workspace", root])
                    workspace_settings(args)
                    self.assertEqual(args.max_turns, 100)

                    with patch.dict(os.environ, {"H2_MAX_TURNS": "150"}):
                        args = parser.parse_args(command + ["--workspace", root])
                        workspace_settings(args)
                        self.assertEqual(args.max_turns, 150)

                        args = parser.parse_args(
                            command + ["--workspace", root, "--max-turns", "200"]
                        )
                        workspace_settings(args)
                        self.assertEqual(args.max_turns, 200)

    def test_invalid_config_is_reported(self):
        from harness2.config import response_limit

        with tempfile.TemporaryDirectory() as root:
            config = Path(root) / "config.toml"
            config.write_text("[runtime]\nmax_turns = true\n", encoding="utf-8")
            with (
                patch.dict(os.environ, {"H2_CONFIG": str(config)}, clear=True),
                self.assertRaisesRegex(ValueError, "runtime.max_turns"),
            ):
                response_limit()
