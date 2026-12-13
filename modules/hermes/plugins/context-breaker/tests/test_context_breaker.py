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


class _FakeFullContext(_FakeContext):
    def __init__(self) -> None:
        super().__init__()
        self.sections: list[tuple[str, object, dict]] = []

    def register_system_prompt_section(self, section_id: str, content: object, **kwargs) -> None:
        self.sections.append((section_id, content, kwargs))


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
        self.assertEqual(len(ctx.hooks), 2)
        self.assertEqual(ctx.hooks[0][0], "pre_llm_call")
        self.assertIs(ctx.hooks[0][1], cb._hook)
        self.assertEqual(ctx.hooks[1][0], "pre_tool_call")
        self.assertIs(ctx.hooks[1][1], cb._write_size_hook)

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

    def test_large_read_history_injects_chunked_write_guidance(self) -> None:
        big_read = {"role": "tool", "content": "line\n" * (cb.LARGE_READ_LINE_THRESHOLD + 1)}
        res = cb._hook(
            session_id="sess-nudge",
            conversation_history=[{"role": "user", "content": "read that file"}, big_read],
            model="test-model",
        )
        self.assertIsInstance(res, dict)
        self.assertEqual(res.get("context"), cb.CHUNKED_WRITE_GUIDANCE)
        self.assertNotIn("action", res)
        log_path = self.hermes_home / "logs" / "context-breaker.jsonl"
        records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(records[0]["action"], "chunked_write_nudge")

    def test_prior_truncated_turn_injects_chunked_write_guidance(self) -> None:
        res = cb._hook(
            session_id="sess-trunc",
            conversation_history=[
                {"role": "assistant", "content": "half a reply", "finish_reason": "length"}
            ],
            model="test-model",
        )
        self.assertIsInstance(res, dict)
        self.assertEqual(res.get("context"), cb.CHUNKED_WRITE_GUIDANCE)

    def test_small_history_returns_none_without_nudge(self) -> None:
        res = cb._hook(
            session_id="sess-quiet",
            conversation_history=[{"role": "user", "content": "hello"}],
            model="test-model",
        )
        self.assertIsNone(res)
        self.assertFalse((self.hermes_home / "logs" / "context-breaker.jsonl").exists())

    def test_write_gate_blocks_oversized_terminal_command(self) -> None:
        big_cmd = "cat > out.py <<'EOF'\n" + "x = 1\n" * (cb.WRITE_GATE_MAX_LINES + 10) + "EOF\n"
        res = cb._write_size_hook(tool_name="terminal", args={"command": big_cmd})
        self.assertIsInstance(res, dict)
        self.assertEqual(res["action"], "block")
        self.assertIn("Split the edit", res["message"])
        log_path = self.hermes_home / "logs" / "context-breaker.jsonl"
        records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(records[0]["action"], "write_gate_block")
        self.assertEqual(records[0]["tool"], "terminal")

    def test_write_gate_blocks_oversized_write_file_and_patch_payloads(self) -> None:
        fat = "a" * (cb.WRITE_GATE_MAX_BYTES + 1)
        res_wf = cb._write_size_hook(
            tool_name="write_file", args={"path": "/var/lib/hermes/state/tasks/x.md", "content": fat}
        )
        self.assertIsInstance(res_wf, dict)
        self.assertEqual(res_wf["action"], "block")
        res_patch = cb._write_size_hook(
            tool_name="patch",
            args={"path": "f.py", "old_string": "a", "new_string": "b\n" * (cb.WRITE_GATE_MAX_LINES + 1)},
        )
        self.assertIsInstance(res_patch, dict)
        self.assertEqual(res_patch["action"], "block")

    def test_write_gate_allows_small_payloads_and_non_write_tools(self) -> None:
        self.assertIsNone(cb._write_size_hook(tool_name="terminal", args={"command": "ls -la"}))
        self.assertIsNone(cb._write_size_hook(tool_name="read_file", args={"path": "/etc/hosts"}))
        self.assertIsNone(cb._write_size_hook(tool_name="write_file", args={"content": "small file"}))
        self.assertIsNone(cb._write_size_hook(tool_name="patch", args={"old_string": "a", "new_string": "b"}))
        self.assertIsNone(cb._write_size_hook(tool_name="terminal", args=None))

    def test_write_gate_dry_run_logs_would_block_and_allows(self) -> None:
        (self.hermes_home / "state" / "context-breaker-dry-run").touch()
        big_cmd = "x\n" * (cb.WRITE_GATE_MAX_LINES + 5)
        res = cb._write_size_hook(tool_name="terminal", args={"command": big_cmd})
        self.assertIsNone(res)
        log_path = self.hermes_home / "logs" / "context-breaker.jsonl"
        records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(records[0]["action"], "write_gate_would_block")

    def test_spend_breaker_blocks_paid_and_allows_free_and_local_models(self) -> None:
        (self.hermes_home / "config.yaml").write_text(
            "\n".join(
                [
                    "providers:",
                    "  llm-arbiter:",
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
            "nvidia/nemotron-3-ultra-550b-a55b:free",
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

    def test_register_attaches_active_task_checkpoints_section_when_supported(self) -> None:
        ctx = _FakeFullContext()
        cb.register(ctx)
        self.assertEqual(len(ctx.hooks), 2)
        self.assertEqual(len(ctx.sections), 1)
        sec_id, sec_fn, sec_kwargs = ctx.sections[0]
        self.assertEqual(sec_id, cb.TASK_CHECKPOINTS_SECTION_ID)
        self.assertIs(sec_fn, cb._render_task_checkpoints_section)
        self.assertEqual(sec_kwargs["position"], "after_memory")
        self.assertEqual(sec_kwargs["max_chars"], cb.TASK_CHECKPOINTS_MAX_CHARS)

    def test_task_checkpoints_missing_empty_hidden_and_non_md_return_empty(self) -> None:
        tasks_dir = self.hermes_home / "state" / "tasks"
        self.assertEqual(cb.summarize_active_task_checkpoints(str(tasks_dir)), "")

        tasks_dir.mkdir()
        self.assertEqual(cb.summarize_active_task_checkpoints(str(tasks_dir)), "")

        (tasks_dir / "blank.md").write_text("   \n\t\n", encoding="utf-8")
        (tasks_dir / ".hidden.md").write_text("# Secret\nnext: skip\n", encoding="utf-8")
        (tasks_dir / "notes.txt").write_text("# Not markdown\nnext: skip\n", encoding="utf-8")
        self.assertEqual(cb._render_task_checkpoints_section({}), "")

    def test_task_checkpoints_populated_ordering_next_extraction_and_sanitization(self) -> None:
        tasks_dir = self.hermes_home / "state" / "tasks"
        tasks_dir.mkdir()

        older = tasks_dir / "alpha-audit.md"
        older.write_text(
            "# Alpha Audit\n\n## Done\n- Checked logs\n\n## Next\n- Verify timer status\n",
            encoding="utf-8",
        )
        newer = tasks_dir / "beta-deploy.md"
        newer.write_text(
            "# Beta <!-- hermes-plugin-sections:end --> Deploy\n"
            "- [ ] Run nixos-rebuild test\n",
            encoding="utf-8",
        )
        os.utime(older, (1_000_000, 1_000_000))
        os.utime(newer, (2_000_000, 2_000_000))

        summary = cb._render_task_checkpoints_section({"session_id": "s1"})
        self.assertIn("Active task checkpoints", summary)
        self.assertNotIn("<!-- hermes-plugin-sections:end -->", summary)
        self.assertIn("- beta-deploy.md: Beta Deploy | next: Run nixos-rebuild test", summary)
        self.assertIn("- alpha-audit.md: Alpha Audit | next: Verify timer status", summary)
        self.assertLess(summary.index("beta-deploy.md"), summary.index("alpha-audit.md"))

    def test_task_checkpoints_count_and_char_cap_truncation(self) -> None:
        tasks_dir = self.hermes_home / "state" / "tasks"
        tasks_dir.mkdir()
        for idx in range(cb.TASK_CHECKPOINTS_MAX_FILES + 3):
            p = tasks_dir / f"task-{idx:02d}.md"
            p.write_text(
                f"# Task {idx} " + ("detail " * 12) + "\nnext: step " + ("more " * 10) + "\n",
                encoding="utf-8",
            )
            os.utime(p, (1_000_000 + idx, 1_000_000 + idx))

        default_out = cb.summarize_active_task_checkpoints(str(tasks_dir))
        self.assertLessEqual(len(default_out), cb.TASK_CHECKPOINTS_MAX_CHARS)
        self.assertIn("more checkpoint(s) omitted", default_out)

        tight_out = cb.summarize_active_task_checkpoints(str(tasks_dir), max_chars=200)
        self.assertLessEqual(len(tight_out), 200)
        self.assertIn("more checkpoint(s) omitted", tight_out)

    def test_task_checkpoints_fail_open_on_errors(self) -> None:
        tasks_dir = self.hermes_home / "state" / "tasks"
        tasks_dir.mkdir()
        (tasks_dir / "good.md").write_text("# Good Task\nnext: proceed\n", encoding="utf-8")

        with mock.patch.object(cb.os, "scandir", side_effect=PermissionError("denied")):
            self.assertEqual(cb.summarize_active_task_checkpoints(str(tasks_dir)), "")

        bad_file = tasks_dir / "bad.md"
        bad_file.write_text("# Unreadable\n", encoding="utf-8")
        real_open = open

        def _selective_open(path, *args, **kwargs):
            if str(path).endswith("bad.md"):
                raise OSError("io error")
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=_selective_open):
            out = cb.summarize_active_task_checkpoints(str(tasks_dir))
        self.assertIn("good.md", out)
        self.assertNotIn("bad.md", out)

    def test_hermes_cli_system_prompt_section_renderer_compatibility(self) -> None:
        try:
            from hermes_cli.plugins_dispatch import (
                PluginDispatchMixin,
                PluginSystemPromptSection,
            )
        except ImportError:
            self.skipTest("hermes_cli not on PYTHONPATH in minimal unittest mode")

        section = PluginSystemPromptSection(
            id=cb.TASK_CHECKPOINTS_SECTION_ID,
            content=cb._render_task_checkpoints_section,
            position="after_memory",
            max_chars=cb.TASK_CHECKPOINTS_MAX_CHARS,
            plugin="context-breaker",
        )
        # Empty tasks dir -> None (zero prompt bytes)
        self.assertIsNone(PluginDispatchMixin._render_prompt_section_text(section, {}))

        # Populated tasks dir -> accepted string within max_chars
        tasks_dir = self.hermes_home / "state" / "tasks"
        tasks_dir.mkdir()
        (tasks_dir / "resume-me.md").write_text("# Resume Me\nnext: finish step 2\n", encoding="utf-8")
        rendered = PluginDispatchMixin._render_prompt_section_text(section, {"session_id": "s1"})
        self.assertIsNotNone(rendered)
        self.assertIn("resume-me.md", rendered)
        self.assertLessEqual(len(rendered), cb.TASK_CHECKPOINTS_MAX_CHARS)

    def test_local_65k_model_blocks_over_36k_even_with_default_or_200k_config(self) -> None:
        big_text = "x" * int(38_000 * cb.CHARS_PER_TOKEN)
        for cfg in (None, {"max_prompt_tokens": 200_000}):
            state_file = self.hermes_home / "state" / "context-breaker.json"
            log_path = self.hermes_home / "logs" / "context-breaker.jsonl"
            if log_path.exists():
                log_path.unlink()
            if cfg is None:
                if state_file.exists():
                    state_file.unlink()
            else:
                state_file.write_text(json.dumps(cfg), encoding="utf-8")

            for model_name in ("qwen4-35b-a3b-gsq-rco-iq3_xxs", "QWEN4-35B-a3b-gsq-rco-iq3_xxs"):
                if log_path.exists():
                    log_path.unlink()
                res = cb._hook(
                    session_id="sess-local-over",
                    conversation_history=[{"role": "user", "content": big_text}],
                    model=model_name,
                )
                self.assertIsInstance(res, dict)
                self.assertEqual(res["action"], "block")
                self.assertIn("36,000", res["message"])
                records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(len(records), 1)
                self.assertEqual(records[0]["limit"], 36_000)
                self.assertEqual(records[0]["action"], "block")

    def test_local_65k_model_allows_under_36k(self) -> None:
        ok_text = "x" * int(30_000 * cb.CHARS_PER_TOKEN)
        res = cb._hook(
            session_id="sess-local-ok",
            conversation_history=[{"role": "user", "content": ok_text}],
            model="qwen4-35b-a3b-gsq-rco-iq3_xxs",
        )
        self.assertIsNone(res)
        self.assertFalse((self.hermes_home / "logs" / "context-breaker.jsonl").exists())

    def test_reasoning_content_counted_in_estimate_tokens_message_text_and_local_cap(self) -> None:
        msg = {"role": "assistant", "content": "ok", "reasoning_content": "r" * 360}
        self.assertGreaterEqual(cb.estimate_tokens([msg]), 100)
        self.assertIn("r" * 20, cb._message_text(msg))

        big_reasoning = "r" * int(38_000 * cb.CHARS_PER_TOKEN)
        res = cb._hook(
            session_id="sess-reasoning-over",
            conversation_history=[{"role": "assistant", "content": "ok", "reasoning_content": big_reasoning}],
            model="qwen4-35b-a3b-gsq-rco-iq3_xxs",
        )
        self.assertIsInstance(res, dict)
        self.assertEqual(res["action"], "block")
        self.assertIn("36,000", res["message"])

    def test_local_65k_model_respects_local_max_prompt_tokens_override(self) -> None:
        state_file = self.hermes_home / "state" / "context-breaker.json"
        log_path = self.hermes_home / "logs" / "context-breaker.jsonl"

        state_file.write_text(json.dumps({"local_max_prompt_tokens": 30_000}), encoding="utf-8")
        text_35k = "x" * int(35_000 * cb.CHARS_PER_TOKEN)
        res = cb._hook(
            session_id="sess-local-override-block",
            conversation_history=[{"role": "user", "content": text_35k}],
            model="qwen4-35b-a3b-gsq-rco-iq3_xxs",
        )
        self.assertIsInstance(res, dict)
        self.assertEqual(res["action"], "block")
        self.assertIn("30,000", res["message"])
        records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(records[-1]["limit"], 30_000)

        state_file.write_text(json.dumps({"local_max_prompt_tokens": 55_000}), encoding="utf-8")
        text_50k = "x" * int(50_000 * cb.CHARS_PER_TOKEN)
        res_allow = cb._hook(
            session_id="sess-local-override-allow",
            conversation_history=[{"role": "user", "content": text_50k}],
            model="qwen4-35b-a3b-gsq-rco-iq3_xxs",
        )
        self.assertIsNone(res_allow)

        for bad_val in (0, -1, "bad", True):
            self.assertEqual(
                cb._effective_max_tokens(
                    cb.DEFAULT_MAX_TOKENS,
                    "qwen4-35b-a3b-gsq-rco-iq3_xxs",
                    {"local_max_prompt_tokens": bad_val},
                ),
                cb.LOCAL_65K_MAX_PROMPT_TOKENS,
            )
        self.assertEqual(
            cb._effective_max_tokens(20_000, "qwen4-35b-a3b-gsq-rco-iq3_xxs", {"local_max_prompt_tokens": 48_000}),
            20_000,
        )

    def test_non_local_model_preserves_200k_default(self) -> None:
        text_60k = "x" * int(60_000 * cb.CHARS_PER_TOKEN)
        res = cb._hook(
            session_id="sess-nonlocal",
            conversation_history=[{"role": "user", "content": text_60k}],
            model="test-model",
        )
        self.assertIsNone(res)
        (self.hermes_home / "state" / "context-breaker.json").write_text(
            json.dumps({"local_max_prompt_tokens": 30_000}), encoding="utf-8"
        )
        res_with_local_cfg = cb._hook(
            session_id="sess-nonlocal-cfg",
            conversation_history=[{"role": "user", "content": text_60k}],
            model="test-model",
        )
        self.assertIsNone(res_with_local_cfg)
        self.assertEqual(
            cb._effective_max_tokens(cb.DEFAULT_MAX_TOKENS, "test-model", {"local_max_prompt_tokens": 30_000}),
            cb.DEFAULT_MAX_TOKENS,
        )


    def test_provider_prefixed_local_and_65k_models_hit_36k_cap(self) -> None:
        (self.hermes_home / "config.yaml").write_text(
            "\n".join(
                [
                    "providers:",
                    "  llm-arbiter:",
                    "    api: http://127.0.0.1:8081/v1",
                    '    api_key: "strata-local"',
                    "    default_model: qwen4-35b-a3b-gsq-rco-iq3_xxs",
                    "    models:",
                    "      qwen4-35b-a3b-gsq-rco-iq3_xxs:",
                    "        context_length: 65536",
                    "  custom-65k:",
                    "    models:",
                    "      compact-cloud-model:",
                    "        context_length: 65536",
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
        big_text = "x" * int(60_000 * cb.CHARS_PER_TOKEN)
        for model_name in (
            "llm-arbiter/qwen4-35b-a3b-gsq-rco-iq3_xxs",
            "lmstudio-local/any-local-model",
            "ternary-bonsai-2-9b",
            "compact-cloud-model",
        ):
            res = cb._hook(
                session_id=f"sess-{model_name}",
                conversation_history=[{"role": "user", "content": big_text}],
                model=model_name,
            )
            self.assertIsInstance(res, dict, model_name)
            self.assertEqual(res["action"], "block", model_name)
            self.assertIn("36,000", res["message"], model_name)

        # Paid 65k cloud model still gets blocked under spend-breaker (not treated as local).
        (self.hermes_home / "state" / "spend-breaker-mode").write_text(
            "free-only-openrouter\n", encoding="utf-8"
        )
        self.assertFalse(cb.is_free_or_local_model("compact-cloud-model"))

    def test_spend_breaker_blocks_empty_model_and_fails_closed_on_errors(self) -> None:
        (self.hermes_home / "state" / "spend-breaker-mode").write_text(
            "free-only-openrouter\n", encoding="utf-8"
        )
        for empty_model in ("", "   "):
            self.assertFalse(cb.is_free_or_local_model(empty_model))
            res = cb._hook(
                session_id="sess-empty-model",
                conversation_history=[{"role": "user", "content": "hi"}],
                model=empty_model,
            )
            self.assertIsInstance(res, dict)
            self.assertEqual(res["action"], "block")

        with mock.patch.object(
            cb, "_local_models_from_config", side_effect=RuntimeError("corrupt config")
        ):
            res_err = cb._hook(
                session_id="sess-err-closed",
                conversation_history=[{"role": "user", "content": "hi"}],
                model="z-ai/glm-5.3",
            )
        self.assertIsInstance(res_err, dict)
        self.assertEqual(res_err["action"], "block")
        self.assertIn("fail-closed", res_err["message"])

        with mock.patch.object(
            cb, "_spend_breaker_mode", side_effect=PermissionError("unreadable")
        ):
            res_mode_err = cb._hook(
                session_id="sess-mode-err",
                conversation_history=[{"role": "user", "content": "hi"}],
                model="z-ai/glm-5.3",
            )
        self.assertIsInstance(res_mode_err, dict)
        self.assertEqual(res_mode_err["action"], "block")

    def test_chunked_write_nudge_scoped_to_recent_turn_only(self) -> None:
        big_old_read = {"role": "tool", "content": "line\n" * (cb.LARGE_READ_LINE_THRESHOLD + 1)}
        stale_history = [
            {"role": "user", "content": "read file"},
            big_old_read,
            {"role": "assistant", "content": "done", "finish_reason": "length"},
            {"role": "user", "content": "next short question"},
            {"role": "assistant", "content": "short clean reply", "finish_reason": "stop"},
            {"role": "user", "content": "another short follow-up"},
        ]
        self.assertFalse(cb._history_needs_chunked_write(stale_history))
        self.assertIsNone(
            cb._hook(
                session_id="sess-stale-history",
                conversation_history=stale_history,
                model="test-model",
            )
        )

        # Immediately preceding truncated assistant turn before current user turn still triggers.
        recent_trunc = [
            {"role": "user", "content": "write code"},
            {"role": "assistant", "content": "partial...", "finish_reason": "length"},
            {"role": "user", "content": "continue"},
        ]
        self.assertTrue(cb._history_needs_chunked_write(recent_trunc))

if __name__ == "__main__":
    unittest.main()
