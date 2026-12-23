"""Model options and thinking levels come from configuration, not a fixed list."""

import unittest

from harness2.models import (
    DEFAULT_THINKING,
    allowed_models,
    configured_models,
    is_model_allowed,
    model_options,
    thinking_levels,
    thinking_options,
    valid_model_id,
)

CHAT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh")
ANTHROPIC_LEVELS = ("none", "low", "medium", "high", "xhigh", "max")


class ModelOptionsTest(unittest.TestCase):
    def test_valid_model_ids(self):
        for model in ("gpt", "vendor/model-1", "a" * 256):
            self.assertTrue(valid_model_id(model), model)
        for model in (None, "", "   ", 7, "a" * 257, "bad\nname"):
            self.assertFalse(valid_model_id(model), model)

    def test_configured_models_put_the_current_selection_first(self):
        env = {"H2_MODEL": "base", "H2_ALLOWED_MODELS": "base extra"}
        self.assertEqual(
            configured_models("current", environ=env), ["current", "base", "extra"]
        )
        self.assertEqual(configured_models(None, environ={}), [])

    def test_allowlist_filters_discovered_models_but_keeps_defaults(self):
        env = {"H2_MODEL": "base", "H2_ALLOWED_MODELS": "listed"}
        self.assertEqual(allowed_models(environ=env), {"listed"})
        self.assertIsNone(allowed_models(environ={}))
        self.assertTrue(is_model_allowed("listed", environ=env))
        self.assertTrue(is_model_allowed("base", environ=env))
        self.assertTrue(is_model_allowed("current", "current", environ=env))
        self.assertFalse(is_model_allowed("other", environ=env))
        self.assertEqual(
            model_options("current", ["listed", "other", "base"], environ=env),
            ["current", "base", "listed"],
        )

    def test_without_an_allowlist_every_discovered_model_is_offered(self):
        self.assertEqual(
            model_options("current", ["z", "a", "z", "", "a" * 257], environ={}),
            ["current", "z", "a"],
        )

    def test_thinking_levels_follow_the_provider(self):
        self.assertEqual(thinking_levels("m", "chat", environ={}), CHAT_LEVELS)
        self.assertEqual(thinking_levels("m", "responses", environ={}), CHAT_LEVELS)
        self.assertEqual(thinking_levels("m", "ollama", environ={}), CHAT_LEVELS)
        self.assertEqual(
            thinking_levels("m", "anthropic", environ={}), ANTHROPIC_LEVELS
        )
        self.assertEqual(
            thinking_levels("m", environ={"H2_PROVIDER": "anthropic"}),
            ANTHROPIC_LEVELS,
        )
        with self.assertRaisesRegex(ValueError, "Invalid H2_PROVIDER"):
            thinking_levels("m", "unknown", environ={})

    def test_thinking_levels_can_be_narrowed_per_model(self):
        env = {"H2_MODEL_EFFORTS": '["low", "high"]'}
        self.assertEqual(thinking_levels("m", "chat", environ=env), ("low", "high"))
        env = {"H2_MODEL_EFFORTS": '{"fast": ["low"], "*": ["medium", "max"]}'}
        self.assertEqual(thinking_levels("fast", "chat", environ=env), ("low",))
        self.assertEqual(
            thinking_levels("other", "anthropic", environ=env), ("medium", "max")
        )

    def test_invalid_effort_configuration_is_rejected(self):
        for raw in ("{", '"low"', '["bogus"]', '{"m": "low"}', '{"m": [1]}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                thinking_levels("m", "chat", environ={"H2_MODEL_EFFORTS": raw})
        self.assertEqual(
            thinking_levels("m", "chat", environ={"H2_MODEL_EFFORTS": "{}"}),
            CHAT_LEVELS,
        )

    def test_thinking_options_start_with_the_runner_default(self):
        options = thinking_options("m", "chat", environ={})
        self.assertEqual(options[0], DEFAULT_THINKING)
        self.assertEqual(options[1:], CHAT_LEVELS)


if __name__ == "__main__":
    unittest.main()
