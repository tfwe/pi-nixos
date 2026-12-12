"""Unit tests for modules/watchdogs/staged-coder-watcher.py (ADR D-77)."""

from __future__ import annotations

import datetime as dt
import importlib.util
import io
import json
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "modules" / "watchdogs" / "staged-coder-watcher.py"


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("staged_coder_watcher", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


WATCHER = _load_module()


def _job_payload(
    job_id: str = "job-101",
    state: str = "running",
    *,
    stage: str = "stage2",
    repo: str = "tfwe/pi-nixos",
    branch: str = "feat/example",
    issue: int | None = 101,
    elapsed_s: int = 42,
    exit_code: int | None = None,
    pr_url: str | None = None,
    finished_at: str | None = None,
) -> dict[str, Any]:
    return {
        "job_id": job_id,
        "state": state,
        "stage": stage,
        "repo": repo,
        "branch": branch,
        "issue": issue,
        "elapsed_s": elapsed_s,
        "exit_code": exit_code,
        "pr_url": pr_url,
        "finished_at": finished_at,
    }


def _completed(rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["wsl-run", "staged-status"],
        returncode=rc,
        stdout=stdout,
        stderr=stderr,
    )


class StagedCoderWatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.state_file = self.tmp_dir / "staged-coder-watcher.json"
        self.creds_dir = self.tmp_dir / "creds"
        self.creds_dir.mkdir()
        (self.creds_dir / "telegram_chat_id").write_text("123456789\n", encoding="utf-8")
        self.now = dt.datetime(2026, 12, 12, 12, 0, 0, tzinfo=dt.UTC)
        self.base_env = {
            "TELEGRAM_BOT_TOKEN": "super-secret-bot-token-xyz",
            "CREDENTIALS_DIRECTORY": str(self.creds_dir),
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _read_state(self) -> dict[str, Any]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def _write_state(self, state: dict[str, Any]) -> None:
        self.state_file.write_text(json.dumps(state), encoding="utf-8")

    def test_empty_rc126_initializes_empty_state_and_exits_zero(self) -> None:
        with mock.patch.object(
            WATCHER.subprocess,
            "run",
            return_value=_completed(rc=126, stderr="no staged-coder jobs found\n"),
        ):
            rc = WATCHER.run_tick(wsl_run="wsl-run", state_file=self.state_file, now=self.now)
        self.assertEqual(rc, 0)
        self.assertTrue(self.state_file.exists())
        state = self._read_state()
        self.assertEqual(state["schema_version"], 1)
        self.assertEqual(state["active_jobs"], {})
        self.assertEqual(state["notified_jobs"], {})

    def test_offline_rc255_and_timeout_leave_state_untouched(self) -> None:
        initial = {
            "schema_version": 1,
            "initialized_at": "2026-12-12T10:00:00Z",
            "active_jobs": {"job-1": _job_payload("job-1", "running")},
            "notified_jobs": {},
        }
        self._write_state(initial)
        before = self.state_file.read_text(encoding="utf-8")

        with mock.patch.object(
            WATCHER.subprocess,
            "run",
            return_value=_completed(rc=255, stderr="ssh: connect to host wsl timed out\n"),
        ):
            rc1 = WATCHER.run_tick(wsl_run="wsl-run", state_file=self.state_file, now=self.now)
        self.assertEqual(rc1, 0)
        self.assertEqual(self.state_file.read_text(encoding="utf-8"), before)

        with mock.patch.object(
            WATCHER.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["wsl-run", "staged-status"], timeout=15),
        ):
            rc2 = WATCHER.run_tick(wsl_run="wsl-run", state_file=self.state_file, now=self.now)
        self.assertEqual(rc2, 0)
        self.assertEqual(self.state_file.read_text(encoding="utf-8"), before)

    def test_cold_start_seeds_terminal_without_telegram_and_tracks_running(self) -> None:
        terminal_job = _job_payload("job-old", "succeeded", exit_code=0)
        with (
            mock.patch.object(
                WATCHER.subprocess,
                "run",
                return_value=_completed(rc=0, stdout=json.dumps(terminal_job)),
            ),
            mock.patch.object(WATCHER, "send_telegram_alert") as tg_mock,
        ):
            rc = WATCHER.run_tick(wsl_run="wsl-run", state_file=self.state_file, now=self.now)
        self.assertEqual(rc, 0)
        tg_mock.assert_not_called()
        state = self._read_state()
        self.assertTrue(state["notified_jobs"]["job-old"]["seeded"])
        self.assertEqual(state["active_jobs"], {})

        state_file_2 = self.tmp_dir / "cold-running.json"
        running_job = _job_payload("job-run", "running")
        with (
            mock.patch.object(
                WATCHER.subprocess,
                "run",
                return_value=_completed(rc=0, stdout=json.dumps(running_job)),
            ),
            mock.patch.object(WATCHER, "send_telegram_alert") as tg_mock_2,
        ):
            rc2 = WATCHER.run_tick(wsl_run="wsl-run", state_file=state_file_2, now=self.now)
        self.assertEqual(rc2, 0)
        tg_mock_2.assert_not_called()
        state2 = json.loads(state_file_2.read_text(encoding="utf-8"))
        self.assertIn("job-run", state2["active_jobs"])
        self.assertEqual(state2["notified_jobs"], {})

    def test_terminal_transitions_send_expected_next_lines_and_pr_url(self) -> None:
        cases = [
            (
                "succeeded",
                "https://github.com/tfwe/pi-nixos/pull/999",
                "Next: wsl-run pr-checks",
            ),
            (
                "failed",
                None,
                "Next: wsl-run staged-logs job-200 100",
            ),
            (
                "cancelled",
                None,
                "Next: wsl-run status",
            ),
        ]
        for terminal_state, pr_url, expected_next in cases:
            sf = self.tmp_dir / f"state-{terminal_state}.json"
            sf.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "initialized_at": "2026-12-12T10:00:00Z",
                        "active_jobs": {"job-200": _job_payload("job-200", "running")},
                        "notified_jobs": {},
                    }
                ),
                encoding="utf-8",
            )
            finished_job = _job_payload(
                "job-200",
                terminal_state,
                exit_code=0 if terminal_state == "succeeded" else 1,
                pr_url=pr_url,
                finished_at="2026-12-12T11:55:00Z",
            )
            with (
                mock.patch.dict(WATCHER.os.environ, self.base_env, clear=True),
                mock.patch.object(
                    WATCHER.subprocess,
                    "run",
                    return_value=_completed(rc=0, stdout=json.dumps(finished_job)),
                ),
                mock.patch.object(WATCHER, "send_telegram_alert") as tg_mock,
            ):
                rc = WATCHER.run_tick(wsl_run="wsl-run", state_file=sf, now=self.now)
            self.assertEqual(rc, 0)
            tg_mock.assert_called_once()
            sent_text = tg_mock.call_args.args[2]
            self.assertIn(expected_next, sent_text)
            if pr_url:
                self.assertIn(f"pr_url: {pr_url}", sent_text)
            else:
                self.assertNotIn("pr_url:", sent_text)
            state = json.loads(sf.read_text(encoding="utf-8"))
            self.assertNotIn("job-200", state["active_jobs"])
            self.assertIn("job-200", state["notified_jobs"])

    def test_fast_job_completing_between_polls_and_duplicate_poll_noop(self) -> None:
        self._write_state(
            {
                "schema_version": 1,
                "initialized_at": "2026-12-12T10:00:00Z",
                "active_jobs": {},
                "notified_jobs": {},
            }
        )
        fast_job = _job_payload(
            "job-fast",
            "succeeded",
            exit_code=0,
            finished_at="2026-12-12T11:59:00Z",
        )
        with (
            mock.patch.dict(WATCHER.os.environ, self.base_env, clear=True),
            mock.patch.object(
                WATCHER.subprocess,
                "run",
                return_value=_completed(rc=0, stdout=json.dumps(fast_job)),
            ),
            mock.patch.object(WATCHER, "send_telegram_alert") as tg_mock,
        ):
            rc1 = WATCHER.run_tick(wsl_run="wsl-run", state_file=self.state_file, now=self.now)
            rc2 = WATCHER.run_tick(wsl_run="wsl-run", state_file=self.state_file, now=self.now)
        self.assertEqual(rc1, 0)
        self.assertEqual(rc2, 0)
        tg_mock.assert_called_once()

    def test_superseded_active_jobs_followup_keep_offline_and_drop_unknown(self) -> None:
        self._write_state(
            {
                "schema_version": 1,
                "initialized_at": "2026-12-12T10:00:00Z",
                "active_jobs": {
                    "job-prev-ok": _job_payload("job-prev-ok", "running"),
                    "job-prev-offline": _job_payload("job-prev-offline", "running"),
                    "job-prev-unknown": _job_payload("job-prev-unknown", "running"),
                },
                "notified_jobs": {},
            }
        )
        latest = _job_payload("job-new", "running")
        prev_done = _job_payload(
            "job-prev-ok",
            "failed",
            exit_code=1,
            finished_at="2026-12-12T11:58:00Z",
        )

        def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            if len(cmd) == 2:
                return _completed(rc=0, stdout=json.dumps(latest))
            target = cmd[2]
            if target == "job-prev-ok":
                return _completed(rc=0, stdout=json.dumps(prev_done))
            if target == "job-prev-offline":
                return _completed(rc=255, stderr="ssh offline")
            if target == "job-prev-unknown":
                return _completed(rc=126, stderr="unknown job_id: job-prev-unknown")
            raise AssertionError(f"unexpected cmd: {cmd}")

        with (
            mock.patch.dict(WATCHER.os.environ, self.base_env, clear=True),
            mock.patch.object(WATCHER.subprocess, "run", side_effect=fake_run),
            mock.patch.object(WATCHER, "send_telegram_alert") as tg_mock,
        ):
            rc = WATCHER.run_tick(wsl_run="wsl-run", state_file=self.state_file, now=self.now)

        self.assertEqual(rc, 0)
        tg_mock.assert_called_once()
        self.assertIn("job-prev-ok", tg_mock.call_args.args[2])
        state = self._read_state()
        self.assertIn("job-prev-ok", state["notified_jobs"])
        self.assertNotIn("job-prev-ok", state["active_jobs"])
        self.assertIn("job-prev-offline", state["active_jobs"])
        self.assertNotIn("job-prev-unknown", state["active_jobs"])
        self.assertIn("job-new", state["active_jobs"])

    def test_stale_finished_at_suppresses_telegram(self) -> None:
        self._write_state(
            {
                "schema_version": 1,
                "initialized_at": "2026-12-12T01:00:00Z",
                "active_jobs": {},
                "notified_jobs": {},
            }
        )
        stale_job = _job_payload(
            "job-stale",
            "succeeded",
            exit_code=0,
            finished_at="2026-12-12T05:00:00Z",  # 7h before self.now
        )
        with (
            mock.patch.dict(WATCHER.os.environ, self.base_env, clear=True),
            mock.patch.object(
                WATCHER.subprocess,
                "run",
                return_value=_completed(rc=0, stdout=json.dumps(stale_job)),
            ),
            mock.patch.object(WATCHER, "send_telegram_alert") as tg_mock,
        ):
            rc = WATCHER.run_tick(wsl_run="wsl-run", state_file=self.state_file, now=self.now)
        self.assertEqual(rc, 0)
        tg_mock.assert_not_called()
        state = self._read_state()
        self.assertTrue(state["notified_jobs"]["job-stale"]["stale"])

    def test_telegram_failure_and_missing_creds_exit_one_without_leaking_token(self) -> None:
        self._write_state(
            {
                "schema_version": 1,
                "initialized_at": "2026-12-12T10:00:00Z",
                "active_jobs": {"job-err": _job_payload("job-err", "running")},
                "notified_jobs": {},
            }
        )
        done_job = _job_payload(
            "job-err",
            "failed",
            exit_code=1,
            finished_at="2026-12-12T11:58:00Z",
        )

        # Missing credentials -> exit 1, job stays un-notified
        with (
            mock.patch.dict(WATCHER.os.environ, {}, clear=True),
            mock.patch.object(
                WATCHER.subprocess,
                "run",
                return_value=_completed(rc=0, stdout=json.dumps(done_job)),
            ),
            mock.patch("sys.stderr", new_callable=io.StringIO) as err_buf,
        ):
            rc_missing = WATCHER.run_tick(wsl_run="wsl-run", state_file=self.state_file, now=self.now)
        self.assertEqual(rc_missing, 1)
        self.assertIn("missing TELEGRAM_BOT_TOKEN", err_buf.getvalue())
        self.assertNotIn("job-err", self._read_state()["notified_jobs"])

        # Telegram HTTP error -> exit 1, job stays un-notified, token never in stderr
        secret_tok = self.base_env["TELEGRAM_BOT_TOKEN"]
        http_err = urllib.error.HTTPError(
            url=f"https://api.telegram.org/bot{secret_tok}/sendMessage",
            code=500,
            msg="Internal Server Error",
            hdrs=None,  # type: ignore[arg-type]
            fp=None,
        )
        with (
            mock.patch.dict(WATCHER.os.environ, self.base_env, clear=True),
            mock.patch.object(
                WATCHER.subprocess,
                "run",
                return_value=_completed(rc=0, stdout=json.dumps(done_job)),
            ),
            mock.patch.object(WATCHER.urllib.request, "urlopen", side_effect=http_err),
            mock.patch("sys.stderr", new_callable=io.StringIO) as err_buf2,
        ):
            rc_fail = WATCHER.run_tick(wsl_run="wsl-run", state_file=self.state_file, now=self.now)
        self.assertEqual(rc_fail, 1)
        self.assertNotIn(secret_tok, err_buf2.getvalue())
        self.assertNotIn("job-err", self._read_state()["notified_jobs"])

    def test_dry_run_makes_zero_state_writes_and_zero_telegram_posts(self) -> None:
        self._write_state(
            {
                "schema_version": 1,
                "initialized_at": "2026-12-12T10:00:00Z",
                "active_jobs": {"job-dry": _job_payload("job-dry", "running")},
                "notified_jobs": {},
            }
        )
        before = self.state_file.read_text(encoding="utf-8")
        done_job = _job_payload(
            "job-dry",
            "succeeded",
            exit_code=0,
            finished_at="2026-12-12T11:59:00Z",
        )
        with (
            mock.patch.dict(WATCHER.os.environ, self.base_env, clear=True),
            mock.patch.object(
                WATCHER.subprocess,
                "run",
                return_value=_completed(rc=0, stdout=json.dumps(done_job)),
            ),
            mock.patch.object(WATCHER, "send_telegram_alert") as tg_mock,
        ):
            rc = WATCHER.run_tick(
                wsl_run="wsl-run",
                state_file=self.state_file,
                dry_run=True,
                now=self.now,
            )
        self.assertEqual(rc, 0)
        tg_mock.assert_not_called()
        self.assertEqual(self.state_file.read_text(encoding="utf-8"), before)


if __name__ == "__main__":
    unittest.main()
