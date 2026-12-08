"""Unit tests for the context-breaker plugin (stdlib unittest, pytest-compatible)."""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PLUGIN_INIT = Path(__file__).resolve().parents[1] / "__init__.py"


def _load_plugin():
    spec = importlib.util.spec_from_file_location("context_breaker_plugin", PLUGIN_INIT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cb = _load_plugin()


class _FakeContext:
    def __init__(self) -> None:
        self.hooks: list[tuple[str, object]] = []

    def register_hook(self, name: str, fn: object) -> None:
        self.hooks.append((name, fn))


class ContextBreakerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.hermes_home = Path(self._tmpdir.name) / ".hermes"
        (self.hermes_home / "state").mkdir(parents=True)
        self._env_patch = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.hermes_home)})
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmpdir.cleanup()

    def test_register_attaches_pre_llm_call(self) -> None:
        ctx = _FakeContext()
        cb.register(ctx)
        self.assertEqual(len(ctx.hooks), 1)
        self.assertEqual(ctx.hooks[0][0], "pre_llm_call")
        self.assertIs(ctx.hooks[0][1], cb._hook)

    def test_estimate_tokens_handles_variants(self) -> None:
        self.assertEqual(cb.estimate_tokens("not-a-list"), 0)
        self.assertEqual(cb.estimate_tokens(None), 0)
        history = [
            {"role": "user", "content": "x" * 36, "reasoning": ["step1"]},
            {"role": "assistant", "tool_calls": [{"name": "read", "args": {"p": "a"}}]},
            "raw-message",
        ]
        tokens = cb.estimate_tokens(history)
        self.assertGreater(tokens, 10)

    def test_under_limit_allows_without_logging(self) -> None:
        res = cb._hook(
            session_id="sess-ok",
            conversation_history=[{"role": "user", "content": "hello"}],
            model="test-model",
        )
        self.assertIsNone(res)
        self.assertFalse((self.hermes_home / "logs" / "context-breaker.jsonl").exists())

    def test_over_limit_blocks_mentions_checkpoint_and_logs(self) -> None:
        (self.hermes_home / "state" / "context-breaker.json").write_text(
            json.dumps({"max_prompt_tokens": 50}), encoding="utf-8"
        )
        res = cb._hook(
            session_id="sess-big",
            conversation_history=[{"role": "user", "content": "a" * 400}],
            model="test-model",
        )
        self.assertIsInstance(res, dict)
        self.assertEqual(res["action"], "block")
        self.assertIn("/var/lib/hermes/state/tasks/", res["message"])

        log_path = self.hermes_home / "logs" / "context-breaker.jsonl"
        self.assertTrue(log_path.exists())
        records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["action"], "block")
        self.assertEqual(records[0]["session_id"], "sess-big")
        self.assertEqual(records[0]["limit"], 50)
        self.assertGreater(records[0]["tokens"], 50)

    def test_invalid_or_non_positive_limit_falls_back_to_default(self) -> None:
        state_file = self.hermes_home / "state" / "context-breaker.json"
        state_file.write_text(json.dumps({"max_prompt_tokens": -5}), encoding="utf-8")
        self.assertEqual(cb._limit(), cb.DEFAULT_MAX_TOKENS)

        state_file.write_text("{not-valid-json", encoding="utf-8")
        self.assertEqual(cb._limit(), cb.DEFAULT_MAX_TOKENS)

    def test_dry_run_logs_would_block_and_allows_turn(self) -> None:
        (self.hermes_home / "state" / "context-breaker.json").write_text(
            json.dumps({"max_prompt_tokens": 20}), encoding="utf-8"
        )
        (self.hermes_home / "state" / "context-breaker-dry-run").touch()

        res = cb._hook(
            session_id="sess-dry",
            conversation_history=[{"role": "user", "content": "b" * 200}],
            model="test-model",
        )
        self.assertIsNone(res)

        log_path = self.hermes_home / "logs" / "context-breaker.jsonl"
        records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["action"], "would_block")

    def test_unexpected_exception_fails_open(self) -> None:
        with mock.patch.object(cb, "estimate_tokens", side_effect=RuntimeError("boom")):
            res = cb._hook(session_id="sess-err", conversation_history=[])
        self.assertIsNone(res)

    def test_spend_breaker_blocks_paid_and_allows_free_and_local_models(self) -> None:
        (self.hermes_home / "config.yaml").write_text(
            "\n".join(
                [
                    "providers:",
                    "  strata-qwen4:",
                    "    api: http://127.0.0.1:8081/v1",
                    '    api_key: "strata-local"',
                    "    default_model: qwen4-35b-a3b-balanced",
                    "    models:",
                    "      qwen4-35b-a3b-balanced:",
                    "        context_length: 131072",
                    "delegation:",
                    "  backends:",
                    "    model_map:",
                    "      options:",
                    "        - name: lmstudio-local",
                    "          provider: openai",
                    "          model: ternary-bonsai-2-9b",
                    "          base_url: http://localhost:1234/v1",
                    '          api_key: "not-needed"',
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        mode_file = self.hermes_home / "state" / "spend-breaker-mode"
        mode_file.write_text("free-only-openrouter\n", encoding="utf-8")

        # Paid model is blocked before any LLM call and logged.
        res_paid = cb._hook(
            session_id="sess-paid",
            conversation_history=[{"role": "user", "content": "hi"}],
            model="z-ai/glm-5.3",
        )
        self.assertIsInstance(res_paid, dict)
        self.assertEqual(res_paid["action"], "block")
        self.assertIn("free-only-openrouter", res_paid["message"])
        spend_log = self.hermes_home / "logs" / "spend-breaker.jsonl"
        self.assertTrue(spend_log.exists())

        # :free and local models are allowed.
        for allowed in (
            "upstage/solar-mini4:free",
            "google/gemma-4-31b-it:free",
            "qwen4-35b-a3b-balanced",
            "ternary-bonsai-2-9b",
        ):
            self.assertIsNone(
                cb._hook(
                    session_id="sess-free",
                    conversation_history=[{"role": "user", "content": "hi"}],
                    model=allowed,
                ),
                f"Expected {allowed} to be allowed under spend-breaker-mode",
            )

        # Dry-run lets paid model through while logging would_block.
        dry_file = self.hermes_home / "state" / "spend-breaker-dry-run"
        dry_file.touch()
        self.assertIsNone(
            cb._hook(
                session_id="sess-dry-spend",
                conversation_history=[{"role": "user", "content": "hi"}],
                model="openai/gpt-oss-20b",
            )
        )
        dry_file.unlink()

        # Removing mode file immediately re-allows paid model.
        mode_file.unlink()
        self.assertIsNone(
            cb._hook(
                session_id="sess-cleared",
                conversation_history=[{"role": "user", "content": "hi"}],
                model="z-ai/glm-5.3",
            )
        )


if __name__ == "__main__":
    unittest.main()
