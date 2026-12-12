"""Unit tests for api-spend-breaker and dispatch-envelope-gate spend enforcement."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "modules" / "watchdogs" / "api-spend-breaker.py"
GATE_DIR = REPO_ROOT / "modules" / "hermes" / "plugins" / "dispatch-envelope-gate"
if str(GATE_DIR) not in sys.path:
    sys.path.insert(0, str(GATE_DIR))

import gate  # noqa: E402


def _load_breaker():
    spec = importlib.util.spec_from_file_location("api_spend_breaker_under_test", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


sb = _load_breaker()

NOW_EPOCH = 1_796_700_000.0


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *exc) -> bool:
        return False


def _run_main(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    now: float = NOW_EPOCH,
) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    patched_env = {"OPENROUTER_API_KEY": "", "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}
    if env:
        patched_env.update(env)
    with (
        mock.patch.dict(os.environ, patched_env, clear=False),
        mock.patch("sys.stdout", out),
        mock.patch("sys.stderr", err),
    ):
        rc = sb.main(argv, now=now)
    return rc, out.getvalue(), err.getvalue()


class SpendIngestionTests(unittest.TestCase):
    def test_extract_monthly_spend_variants(self) -> None:
        self.assertAlmostEqual(
            sb.extract_monthly_spend({"data": {"usage_monthly": 4.25, "usage": 99.0}}),
            4.25,
        )
        self.assertAlmostEqual(
            sb.extract_monthly_spend(
                {"data": {"usage_monthly": 4.0, "byok_usage_monthly": 1.5}}
            ),
            5.5,
        )
        self.assertAlmostEqual(
            sb.extract_monthly_spend({"data": {"usage": 3.1}}),
            3.1,
        )
        with self.assertRaises(ValueError):
            sb.extract_monthly_spend({"data": {"label": "no-usage"}})

    def test_collect_openrouter_keys_dedupes_and_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cred_dir = Path(tmp)
            (cred_dir / "supermemory_openai_api_key").write_text(
                "sk-or-key-1\n", encoding="utf-8"
            )
            with mock.patch.dict(
                os.environ,
                {"OPENROUTER_API_KEY": "sk-or-key-1", "CREDENTIALS_DIRECTORY": str(cred_dir)},
            ):
                self.assertEqual(sb.collect_openrouter_keys(), ["sk-or-key-1"])

            (cred_dir / "supermemory_openai_api_key").write_text(
                "sk-or-key-2\n", encoding="utf-8"
            )
            with mock.patch.dict(
                os.environ,
                {"OPENROUTER_API_KEY": "sk-or-key-1", "CREDENTIALS_DIRECTORY": str(cred_dir)},
            ):
                self.assertEqual(sb.collect_openrouter_keys(), ["sk-or-key-1", "sk-or-key-2"])

            (cred_dir / "supermemory_openai_api_key").write_text(
                "not-openrouter-key\n", encoding="utf-8"
            )
            with mock.patch.dict(
                os.environ,
                {"OPENROUTER_API_KEY": "sk-or-key-1", "CREDENTIALS_DIRECTORY": str(cred_dir)},
            ):
                self.assertEqual(sb.collect_openrouter_keys(), ["sk-or-key-1"])

    def test_live_fetch_writes_spend_and_failure_preserves_file_without_key_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            cred_dir = Path(tmp) / "creds"
            cred_dir.mkdir()
            (cred_dir / "supermemory_openai_api_key").write_text(
                "sk-or-sm-secret\n", encoding="utf-8"
            )

            responses = [
                _FakeHTTPResponse({"data": {"usage_monthly": 2.5}}),
                _FakeHTTPResponse({"data": {"usage_monthly": 1.75}}),
            ]
            with mock.patch.object(urllib.request, "urlopen", side_effect=responses):
                rc, out, err = _run_main(
                    ["--state-dir", str(state_dir)],
                    env={
                        "OPENROUTER_API_KEY": "sk-or-main-secret",
                        "CREDENTIALS_DIRECTORY": str(cred_dir),
                    },
                )
            self.assertEqual(rc, 0, err)
            self.assertIn("OK ($4.25 < $7.00/mo)", out)
            self.assertEqual(
                (state_dir / "monthly-spend-usd.txt").read_text(encoding="utf-8").strip(),
                "4.2500",
            )

            # Failed fetch must preserve previous file and never leak the key in stderr.
            with mock.patch.object(
                urllib.request,
                "urlopen",
                side_effect=urllib.error.URLError("timeout"),
            ):
                rc_fail, _, err_fail = _run_main(
                    ["--state-dir", str(state_dir)],
                    env={
                        "OPENROUTER_API_KEY": "sk-or-main-secret",
                        "CREDENTIALS_DIRECTORY": str(cred_dir),
                    },
                )
            self.assertEqual(rc_fail, 1)
            self.assertIn("ERROR:", err_fail)
            self.assertNotIn("sk-or-main-secret", err_fail)
            self.assertNotIn("sk-or-sm-secret", err_fail)
            self.assertEqual(
                (state_dir / "monthly-spend-usd.txt").read_text(encoding="utf-8").strip(),
                "4.2500",
            )


class SpendThresholdAndAlertTests(unittest.TestCase):
    def test_thresholds_and_rate_limited_telegram_alerts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir()
            spend_file = state_dir / "monthly-spend-usd.txt"
            mode_file = state_dir / "spend-breaker-mode"
            sent_texts: list[str] = []

            def _fake_urlopen(req, timeout=15):
                body = req.data.decode("utf-8") if req.data else ""
                sent_texts.append(body)
                return _FakeHTTPResponse({"ok": True})

            env = {
                "TELEGRAM_BOT_TOKEN": "bot-token-test",
                "TELEGRAM_CHAT_ID": "999999",
            }

            with mock.patch.object(urllib.request, "urlopen", side_effect=_fake_urlopen):
                # 1. Under $7: OK, no mode file, no alert.
                spend_file.write_text("3.50\n", encoding="utf-8")
                mode_file.write_text("free-only-openrouter\n", encoding="utf-8")
                rc, out, _ = _run_main(["--state-dir", str(state_dir), "--no-fetch"], env=env, now=NOW_EPOCH)
                self.assertEqual(rc, 0)
                self.assertIn("OK ($3.50", out)
                self.assertFalse(mode_file.exists())
                self.assertEqual(len(sent_texts), 0)

                # 2. $7.50: WARN, no mode file, 1 Telegram alert.
                spend_file.write_text("7.50\n", encoding="utf-8")
                rc, out, _ = _run_main(["--state-dir", str(state_dir), "--no-fetch"], env=env, now=NOW_EPOCH + 60)
                self.assertEqual(rc, 0)
                self.assertIn("WARN_THRESHOLD_REACHED", out)
                self.assertFalse(mode_file.exists())
                self.assertEqual(len(sent_texts), 1)
                self.assertIn("WARN", sent_texts[0])

                # 3. Same level 1h later: rate-limited (still 1 alert).
                spend_file.write_text("8.25\n", encoding="utf-8")
                rc, _, _ = _run_main(["--state-dir", str(state_dir), "--no-fetch"], env=env, now=NOW_EPOCH + 3660)
                self.assertEqual(rc, 0)
                self.assertEqual(len(sent_texts), 1)

                # 4. Escalation to >= $10: HARD trip, writes mode file, alerts immediately.
                spend_file.write_text("10.50\n", encoding="utf-8")
                rc, out, _ = _run_main(["--state-dir", str(state_dir), "--no-fetch"], env=env, now=NOW_EPOCH + 4000)
                self.assertEqual(rc, 0)
                self.assertIn("HARD_BREAKER_TRIPPED", out)
                self.assertEqual(mode_file.read_text(encoding="utf-8").strip(), "free-only-openrouter")
                self.assertEqual(len(sent_texts), 2)
                self.assertIn("HARD+BREAKER+TRIPPED", sent_texts[1])

                # 5. Same hard level within cooldown: no duplicate spam.
                rc, _, _ = _run_main(["--state-dir", str(state_dir), "--no-fetch"], env=env, now=NOW_EPOCH + 7600)
                self.assertEqual(rc, 0)
                self.assertEqual(len(sent_texts), 2)

                # 6. After 24h cooldown expires: reminder alert sent.
                rc, _, _ = _run_main(["--state-dir", str(state_dir), "--no-fetch"], env=env, now=NOW_EPOCH + 4000 + 86_500)
                self.assertEqual(rc, 0)
                self.assertEqual(len(sent_texts), 3)

                # 7. Drop back < $7 clears mode file and resets alert level; re-trip alerts again.
                spend_file.write_text("1.00\n", encoding="utf-8")
                _run_main(["--state-dir", str(state_dir), "--no-fetch"], env=env, now=NOW_EPOCH + 4000 + 86_600)
                self.assertFalse(mode_file.exists())
                spend_file.write_text("11.00\n", encoding="utf-8")
                _run_main(["--state-dir", str(state_dir), "--no-fetch"], env=env, now=NOW_EPOCH + 4000 + 86_700)
                self.assertEqual(len(sent_texts), 4)

    def test_dry_run_spend_does_not_mutate_state_or_alert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir()
            with mock.patch.object(urllib.request, "urlopen") as mocked_open:
                rc, out, _ = _run_main(
                    ["--state-dir", str(state_dir), "--dry-run-spend", "12.5"],
                    env={"TELEGRAM_BOT_TOKEN": "bot-token-test", "TELEGRAM_CHAT_ID": "999999"},
                )
            self.assertEqual(rc, 0)
            self.assertIn("HARD_BREAKER_TRIPPED", out)
            mocked_open.assert_not_called()
            self.assertFalse((state_dir / "spend-breaker-mode").exists())
            self.assertFalse((state_dir / "monthly-spend-usd.txt").exists())


class DelegationSpendEnforcementTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.hermes_home = Path(self._tmpdir.name) / ".hermes"
        (self.hermes_home / "state").mkdir(parents=True)
        (self.hermes_home / "config.yaml").write_text(
            "\n".join(
                [
                    "delegation:",
                    "  backends:",
                    "    model_map:",
                    "      options:",
                    "        - name: researcher",
                    "          provider: openrouter",
                    "          model: google/gemma-4-31b-it:free",
                    "        - name: verifier",
                    "          provider: openrouter",
                    "          model: particle-ai/particle-1:free",
                    "        - name: paid-coder",
                    "          provider: openrouter",
                    "          model: openai/gpt-oss-20b",
                    "        - name: lmstudio-local",
                    "          provider: openai",
                    "          model: ternary-bonsai-2-9b",
                    "          base_url: http://127.0.0.1:1234/v1",
                    '          api_key: "not-needed"',
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        self._env_patch = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.hermes_home)})
        self._env_patch.start()
        gate._REPEAT_COUNTS.clear()
        gate._ROUTES_CACHE = None
        gate._TOOL_FREE_CACHE = None

    def tearDown(self) -> None:
        gate._REPEAT_COUNTS.clear()
        gate._ROUTES_CACHE = None
        gate._TOOL_FREE_CACHE = None
        self._env_patch.stop()
        self._tmpdir.cleanup()

    @staticmethod
    def _brief() -> str:
        return (
            "TASK: Verify the module contract and report counts.\n"
            "FACTS: Service unit is modules/watchdogs.nix.\n"
            "PATHS: /repo/modules/watchdogs.nix\n"
            "OUTPUT: Return matching line numbers.\n"
            "CHECK: Confirm expected attributes exist.\n"
            "CEILING: max 4 turns"
        )

    def test_paid_route_and_explicit_paid_model_blocked_when_breaker_tripped(self) -> None:
        # Allowed before breaker trips.
        self.assertIsNone(
            gate.validate_dispatch(
                "delegate_task",
                {"tasks": [{"goal": self._brief(), "option": "paid-coder"}]},
            )
        )

        # Trip breaker.
        (self.hermes_home / "state" / "spend-breaker-mode").write_text(
            "free-only-openrouter\n", encoding="utf-8"
        )

        res_paid_route = gate.validate_dispatch(
            "delegate_task",
            {"tasks": [{"goal": self._brief(), "option": "paid-coder"}]},
        )
        self.assertIsNotNone(res_paid_route)
        self.assertEqual(res_paid_route["action"], "block")
        self.assertIn("free-only-openrouter", res_paid_route["message"])

        res_paid_override = gate.validate_dispatch(
            "delegate_task",
            {
                "tasks": [
                    {
                        "goal": self._brief(),
                        "option": "researcher",
                        "model": "z-ai/glm-5.3",
                    }
                ]
            },
        )
        self.assertIsNotNone(res_paid_override)
        self.assertEqual(res_paid_override["action"], "block")
        self.assertIn("z-ai/glm-5.3", res_paid_override["message"])

        # Free and local routes remain allowed.
        self.assertIsNone(
            gate.validate_dispatch(
                "delegate_task",
                {"tasks": [{"goal": self._brief(), "option": "researcher"}]},
            )
        )
        self.assertIsNone(
            gate.validate_dispatch(
                "delegate_task",
                {"tasks": [{"goal": self._brief(), "option": "lmstudio-local"}]},
            )
        )

        # Paid model override on a local base route must be blocked fail-closed.
        res_local_paid_override = gate.validate_dispatch(
            "delegate_task",
            {
                "tasks": [
                    {
                        "goal": self._brief(),
                        "option": "lmstudio-local",
                        "model": "z-ai/glm-5.3",
                    }
                ]
            },
        )
        self.assertIsNotNone(res_local_paid_override)
        self.assertEqual(res_local_paid_override["action"], "block")
        self.assertIn("z-ai/glm-5.3", res_local_paid_override["message"])

        # Known local model override on local route remains allowed.
        self.assertIsNone(
            gate.validate_dispatch(
                "delegate_task",
                {
                    "tasks": [
                        {
                            "goal": self._brief(),
                            "option": "lmstudio-local",
                            "model": "ternary-bonsai-2-9b",
                        }
                    ]
                },
            )
        )

        # Unmapped route missing from config.yaml fails closed under spend breaker.
        (self.hermes_home / "dispatch-gate.json").write_text(
            '{"routes": ["unmapped-route"]}', encoding="utf-8"
        )
        gate._ROUTES_CACHE = None
        res_unmapped = gate.validate_dispatch(
            "delegate_task",
            {"tasks": [{"goal": self._brief(), "option": "unmapped-route"}]},
        )
        self.assertIsNotNone(res_unmapped)
        self.assertEqual(res_unmapped["action"], "block")
        self.assertIn("unmapped-route", res_unmapped["message"])
        self.assertFalse(gate._is_free_or_local_route("", is_local=False))


if __name__ == "__main__":
    unittest.main()
