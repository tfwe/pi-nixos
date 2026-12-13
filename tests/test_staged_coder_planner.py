"""Offline unit tests for scripts/wsl/staged_coder_planner.py."""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = REPO_ROOT / "scripts" / "wsl" / "staged_coder_planner.py"

SPEC = importlib.util.spec_from_file_location("staged_coder_planner", HELPER_PATH)
assert SPEC is not None and SPEC.loader is not None
PLANNER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PLANNER)


class _FakePlannerServer:
    def __init__(self, reply_content: str, status: int = 200) -> None:
        self.reply_content = reply_content
        self.status = status
        self.last_body: dict = {}
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                parent.last_body = json.loads(self.rfile.read(length).decode("utf-8"))
                payload = json.dumps(
                    {"choices": [{"message": {"content": parent.reply_content}}]}
                ).encode("utf-8")
                self.send_response(parent.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self._httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._httpd.server_port}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> _FakePlannerServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class StagedCoderPlannerTests(unittest.TestCase):
    def test_count_today_agy_calls_filters_by_utc_day(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "agy-usage.jsonl"
            journal.write_text(
                "\n".join(
                    [
                        json.dumps({"ts": "2026-12-11T23:59:00Z", "mode": "plan"}),
                        json.dumps({"ts": "2026-12-12T01:00:00Z", "mode": "plan"}),
                        json.dumps({"timestamp": "2026-12-12T05:30:00Z", "mode": "accept-edits"}),
                        "{not-valid-json",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            self.assertEqual(PLANNER.count_today_agy_calls(journal, today_utc="2026-12-12"), 2)
            self.assertEqual(PLANNER.count_today_agy_calls(journal, today_utc="2026-12-13"), 0)

    def test_cli_check_budget_enforces_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "agy-usage.jsonl"
            journal.write_text(
                json.dumps({"ts": "2026-12-12T02:00:00Z"}) + "\n"
                + json.dumps({"ts": "2026-12-12T03:00:00Z"}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(
                PLANNER.main(
                    ["check-budget", "--journal", str(journal), "--limit", "3", "--today-utc", "2026-12-12"]
                ),
                0,
            )
            self.assertEqual(
                PLANNER.main(
                    ["check-budget", "--journal", str(journal), "--limit", "2", "--today-utc", "2026-12-12"]
                ),
                3,
            )
            self.assertEqual(
                PLANNER.main(
                    ["check-budget", "--journal", str(journal), "--limit", "0", "--today-utc", "2026-12-12"]
                ),
                0,
            )

    def test_check_agy_output_detects_quota_and_valid_plans(self) -> None:
        valid_plan = "\n".join(f"Line {i}: edit rate limit quota guard" for i in range(1, 14))
        self.assertEqual(PLANNER.check_agy_output(0, valid_plan), (True, "ok"))
        self.assertEqual(
            PLANNER.check_agy_output(0, valid_plan, stderr_text="HTTP 429 quota exceeded"),
            (False, "agy_quota_or_rate_limit"),
        )
        self.assertEqual(
            PLANNER.check_agy_output(0, "Error: HTTP 429 quota exceeded for gemini-4-neon-low"),
            (False, "agy_quota_or_rate_limit"),
        )
        self.assertEqual(PLANNER.check_agy_output(1, "generic failure"), (False, "agy_exit_1"))
        self.assertEqual(PLANNER.check_agy_output(0, "short"), (False, "agy_plan_too_short"))

    def test_local_and_deepseek_fallback_plan_roundtrip(self) -> None:
        plan_body = "# Blueprint\n" + "\n".join(f"- Step {i}: update target module" for i in range(1, 12))
        with _FakePlannerServer(plan_body) as srv, tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prompt_file = tmp_path / "prompt.txt"
            out_file = tmp_path / "plan.md"
            prompt_file.write_text("Plan this PR.", encoding="utf-8")

            with mock.patch.dict(os.environ, {"TEST_PLANNER_KEY": "dummy-key"}):
                rc_local = PLANNER.main(
                    [
                        "plan",
                        "--provider",
                        "local",
                        "--base-url",
                        srv.base_url,
                        "--api-key-env",
                        "TEST_PLANNER_KEY",
                        "--model",
                        "qwen4-local",
                        "--prompt-file",
                        str(prompt_file),
                        "--out",
                        str(out_file),
                    ]
                )
                self.assertEqual(rc_local, 0)
                self.assertIn("# Blueprint", out_file.read_text(encoding="utf-8"))
                self.assertEqual(
                    srv.last_body.get("chat_template_kwargs", {}).get("reasoning_effort"),
                    "low",
                )

                rc_ds = PLANNER.main(
                    [
                        "plan",
                        "--provider",
                        "deepseek",
                        "--base-url",
                        srv.base_url,
                        "--api-key-env",
                        "TEST_PLANNER_KEY",
                        "--model",
                        "deepseek/deepseek-v4.1-flash",
                        "--prompt-file",
                        str(prompt_file),
                        "--out",
                        str(out_file),
                    ]
                )
                self.assertEqual(rc_ds, 0)
                self.assertEqual(srv.last_body.get("reasoning"), {"effort": "low"})


    def test_plan_cli_returns_two_on_http_500_and_short_reply(self) -> None:
        with _FakePlannerServer("server boom", status=500) as srv, tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prompt_file = tmp_path / "prompt.txt"
            out_file = tmp_path / "plan_500.md"
            prompt_file.write_text("Plan this PR.", encoding="utf-8")
            with mock.patch.dict(os.environ, {"TEST_PLANNER_KEY": "dummy-key"}):
                rc = PLANNER.main(
                    [
                        "plan",
                        "--provider",
                        "local",
                        "--base-url",
                        srv.base_url,
                        "--api-key-env",
                        "TEST_PLANNER_KEY",
                        "--model",
                        "qwen4-local",
                        "--prompt-file",
                        str(prompt_file),
                        "--out",
                        str(out_file),
                    ]
                )
            self.assertEqual(rc, 2)
            self.assertFalse(out_file.exists())

        with _FakePlannerServer("too short", status=200) as srv, tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prompt_file = tmp_path / "prompt.txt"
            out_file = tmp_path / "plan_short.md"
            prompt_file.write_text("Plan this PR.", encoding="utf-8")
            with mock.patch.dict(os.environ, {"TEST_PLANNER_KEY": "dummy-key"}):
                rc = PLANNER.main(
                    [
                        "plan",
                        "--provider",
                        "local",
                        "--base-url",
                        srv.base_url,
                        "--api-key-env",
                        "TEST_PLANNER_KEY",
                        "--model",
                        "qwen4-local",
                        "--prompt-file",
                        str(prompt_file),
                        "--out",
                        str(out_file),
                    ]
                )
            self.assertEqual(rc, 2)
            self.assertFalse(out_file.exists())


if __name__ == "__main__":
    unittest.main()
