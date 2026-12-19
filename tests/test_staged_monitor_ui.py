"""Unit tests for scripts/staged-monitor-ui.py (ADR D-93).

Hermetic: no network beyond loopback, no writes outside temp dirs, and the
monitor must never mutate the state directory it is pointed at.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "staged-monitor-ui.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("staged_monitor_ui", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


monitor = _load_module()

JOB_A = "20260101T000000Z-aaaaaaaa"
JOB_B = "20260102T000000Z-bbbbbbbb"
META_DEFAULTS = {
    "job_id": JOB_A,
    "repo": "tfwe/pi-nixos",
    "branch": "feat/example",
    "title": "example job",
    "issue": 1,
    "pid": 0,
    "pgid": 0,
    "started_at": "2026-01-01T00:00:00Z",
}


def _make_job(state_dir: Path, job_id: str, **meta_overrides) -> Path:
    job_dir = state_dir / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    meta = dict(META_DEFAULTS)
    meta["job_id"] = job_id
    meta.update(meta_overrides)
    (job_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return job_dir


class ParseLogEventsTest(unittest.TestCase):
    def test_strip_ansi(self) -> None:
        self.assertEqual(monitor.strip_ansi("\x1b[31mred\x1b[0m text"), "red text")

    def test_stage_banner(self) -> None:
        events = monitor.parse_log_events("==> Stage 2: Execute\n")
        self.assertEqual(events, [{"type": "stage", "text": "Stage 2: Execute"}])

    def test_cot_block_preserves_reasoning_with_duration(self) -> None:
        log = "reasoning line one\nreasoning line two\n∴ Thought for 3.2s\n"
        events = monitor.parse_log_events(log)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "cot")
        self.assertEqual(events[0]["text"], "reasoning line one\nreasoning line two")
        self.assertEqual(events[0]["duration"], "3.2s")

    def test_assistant_bubble_multiline(self) -> None:
        log = "⚕ Hermes\nhello\nworld\n"
        events = monitor.parse_log_events(log)
        self.assertEqual(
            events, [{"type": "assistant", "text": "hello\nworld"}]
        )

    def test_assistant_banner_variant(self) -> None:
        log = "☤ Hermes\nhi there\n"
        events = monitor.parse_log_events(log)
        self.assertEqual(events, [{"type": "assistant", "text": "hi there"}])

    def test_tool_line_with_parenthesized_timing(self) -> None:
        events = monitor.parse_log_events("🔎 searched for X (0.4s)\n")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "tool")
        self.assertEqual(events[0]["timing"], "0.4s")

    def test_tool_line_with_bare_timing(self) -> None:
        events = monitor.parse_log_events("💻 $ chmod +x script.sh + 7 commands  0.2s\n")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "tool")
        self.assertEqual(events[0]["timing"], "0.2s")

    def test_tool_line_with_ms_timing_and_no_timing(self) -> None:
        events = monitor.parse_log_events("📄 read file 120ms\n🔎 plain lookup\n")
        self.assertEqual(events[0]["timing"], "120ms")
        self.assertEqual(events[1]["timing"], None)

    def test_footer_fields(self) -> None:
        log = "Session: abc123 · Duration: 2m · Messages: 46\n"
        events = monitor.parse_log_events(log)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "footer")
        self.assertEqual(
            events[0]["fields"],
            {"Session": "abc123", "Duration": "2m", "Messages": "46"},
        )

    def test_dividers_emit_no_events(self) -> None:
        events = monitor.parse_log_events("────────\n━━━━━━━━\n────\n")
        self.assertEqual(events, [])

    def test_mixed_transcript_order(self) -> None:
        log = (
            "==> Preflight\n"
            "thinking hard\n"
            "∴ Thought for 1.5s\n"
            "⚕ Hermes\n"
            "all good\n"
            "🔎 grep foo (0.1s)\n"
            "Session: s1 · Duration: 9s · Messages: 3\n"
        )
        events = monitor.parse_log_events(log)
        self.assertEqual([e["type"] for e in events], ["stage", "cot", "assistant", "tool", "footer"])


class JobDiscoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_list_jobs_newest_first_with_is_latest(self) -> None:
        _make_job(self.state_dir, JOB_A, pid=0)
        _make_job(self.state_dir, JOB_B, pid=0)
        (self.state_dir / "latest").write_text(JOB_B, encoding="utf-8")
        jobs = monitor.list_jobs(self.state_dir)
        self.assertEqual([j["job_id"] for j in jobs], [JOB_B, JOB_A])
        self.assertTrue(jobs[0]["is_latest"])
        self.assertFalse(jobs[1]["is_latest"])

    def test_list_jobs_ignores_non_job_dirs_and_missing_meta(self) -> None:
        (self.state_dir / "jobs" / "not-a-job").mkdir(parents=True)
        _make_job(self.state_dir, JOB_A, pid=0)
        jobs = monitor.list_jobs(self.state_dir)
        self.assertEqual([j["job_id"] for j in jobs], [JOB_A])

    def test_list_jobs_empty_state_dir(self) -> None:
        self.assertEqual(monitor.list_jobs(self.state_dir), [])

    def test_state_transitions(self) -> None:
        # succeeded: exit code 0
        job = _make_job(self.state_dir, JOB_A, pid=0)
        (job / "exit_code.txt").write_text("0\n", encoding="utf-8")
        (job / "finished_at.txt").write_text("2026-01-01T00:01:00Z\n", encoding="utf-8")
        meta = monitor.load_job_meta(self.state_dir, JOB_A)
        self.assertEqual(meta["state"], "succeeded")
        self.assertEqual(meta["exit_code"], 0)
        self.assertEqual(meta["elapsed_s"], 60)

        # failed: non-zero exit code
        job_b = _make_job(self.state_dir, JOB_B, pid=0)
        (job_b / "exit_code.txt").write_text("1\n", encoding="utf-8")
        self.assertEqual(monitor.load_job_meta(self.state_dir, JOB_B)["state"], "failed")

        # cancelled: cancelled marker wins
        (job_b / "cancelled").write_text("", encoding="utf-8")
        self.assertEqual(monitor.load_job_meta(self.state_dir, JOB_B)["state"], "cancelled")

        # running: live pid (this test process), no exit marker
        job_c_dir = self.state_dir / "jobs" / "20260103T000000Z-cccccccc"
        job_c_dir.mkdir(parents=True)
        meta_c = dict(META_DEFAULTS)
        meta_c["job_id"] = "20260103T000000Z-cccccccc"
        meta_c["pid"] = os.getpid()
        (job_c_dir / "meta.json").write_text(json.dumps(meta_c), encoding="utf-8")
        self.assertEqual(
            monitor.load_job_meta(self.state_dir, "20260103T000000Z-cccccccc")["state"],
            "running",
        )

    def test_latest_resolution(self) -> None:
        _make_job(self.state_dir, JOB_A, pid=0)
        (self.state_dir / "latest").write_text(JOB_A, encoding="utf-8")
        resolved_id, job_dir = monitor.resolve_job_dir(self.state_dir, "latest")
        self.assertEqual(resolved_id, JOB_A)
        self.assertEqual(job_dir.name, JOB_A)

    def test_latest_missing_raises(self) -> None:
        with self.assertRaises(FileNotFoundError):
            monitor.resolve_job_dir(self.state_dir, "latest")

    def test_snapshot_schema(self) -> None:
        job = _make_job(self.state_dir, JOB_A, pid=0)
        (job / "run.log").write_text("==> Preflight\n", encoding="utf-8")
        snapshot = monitor.job_snapshot(self.state_dir, JOB_A)
        self.assertEqual(sorted(snapshot.keys()), ["events", "job"])
        self.assertEqual(
            sorted(snapshot["job"].keys()),
            sorted(
                [
                    "job_id", "state", "stage", "repo", "branch", "title", "issue",
                    "started_at", "finished_at", "elapsed_s", "exit_code", "pr_url",
                    "is_latest",
                ]
            ),
        )
        self.assertEqual(snapshot["events"], [{"type": "stage", "text": "Preflight"}])

    def test_default_state_dir_env_override(self) -> None:
        override = self.state_dir / "custom-state"
        with mock.patch.dict(os.environ, {"STAGED_MONITOR_STATE_DIR": str(override)}):
            self.assertEqual(monitor.resolve_default_state_dir(), override)


class JobIdValidationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_valid_ids(self) -> None:
        self.assertEqual(monitor.validate_job_id("latest"), "latest")
        self.assertEqual(monitor.validate_job_id(JOB_A), JOB_A)

    def test_invalid_ids_raise_value_error(self) -> None:
        for bad in ("../etc", "a/b", "bad_id", "..", "", "%2e%2e", JOB_A.upper()):
            with self.assertRaises(ValueError, msg=bad):
                monitor.validate_job_id(bad)

    def test_resolve_job_dir_rejects_traversal(self) -> None:
        with self.assertRaises(ValueError):
            monitor.resolve_job_dir(self.state_dir, "../etc")

    def test_resolve_job_dir_unknown_raises(self) -> None:
        with self.assertRaises(FileNotFoundError):
            monitor.resolve_job_dir(self.state_dir, JOB_A)


class HttpApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name)
        job_a = _make_job(self.state_dir, JOB_A, pid=0)
        (job_a / "run.log").write_text(
            "==> Preflight\nthinking\n∴ Thought for 1s\n⚕ Hermes\nok\n", encoding="utf-8"
        )
        (job_a / "exit_code.txt").write_text("0\n", encoding="utf-8")
        _make_job(self.state_dir, JOB_B, pid=0)
        (self.state_dir / "latest").write_text(JOB_B, encoding="utf-8")

        self.server = monitor.create_server("127.0.0.1", 0, self.state_dir)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()
        self._tmp.cleanup()

    def _get(self, path: str) -> tuple[int, str, bytes]:
        url = f"http://127.0.0.1:{self.port}{path}"
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                return resp.status, resp.headers.get("Content-Type", ""), resp.read()
        except urllib.error.HTTPError as exc:
            body = exc.read()
            exc.close()
            return exc.code, exc.headers.get("Content-Type", ""), body

    def test_index_serves_html(self) -> None:
        status, ctype, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b"<!doctype html>", body.lower())
        self.assertIn(b"staged-coder monitor", body)

    def test_list_jobs_endpoint(self) -> None:
        status, ctype, body = self._get("/api/jobs")
        self.assertEqual(status, 200)
        self.assertIn("application/json", ctype)
        payload = json.loads(body)
        self.assertEqual(payload["latest"], JOB_B)
        self.assertEqual([j["job_id"] for j in payload["jobs"]], [JOB_B, JOB_A])

    def test_job_detail_endpoint(self) -> None:
        status, _ctype, body = self._get(f"/api/jobs/{JOB_A}")
        self.assertEqual(status, 200)
        snapshot = json.loads(body)
        self.assertEqual(snapshot["job"]["job_id"], JOB_A)
        self.assertEqual(snapshot["job"]["state"], "succeeded")
        self.assertEqual([e["type"] for e in snapshot["events"]], ["stage", "cot", "assistant"])

    def test_latest_endpoint(self) -> None:
        status, _ctype, body = self._get("/api/jobs/latest")
        self.assertEqual(status, 200)
        snapshot = json.loads(body)
        self.assertEqual(snapshot["job"]["job_id"], JOB_B)

    def test_traversal_job_id_returns_400(self) -> None:
        status, _ctype, _body = self._get("/api/jobs/..%2Fetc")
        self.assertEqual(status, 400)

    def test_invalid_job_id_returns_400(self) -> None:
        status, _ctype, _body = self._get("/api/jobs/bad_id")
        self.assertEqual(status, 400)

    def test_unknown_job_returns_404(self) -> None:
        status, _ctype, _body = self._get("/api/jobs/20260101T000000Z-deadbeef")
        self.assertEqual(status, 404)

    def test_unknown_route_returns_404(self) -> None:
        status, _ctype, _body = self._get("/api/nope")
        self.assertEqual(status, 404)

    def test_server_never_mutates_state_dir(self) -> None:
        def snapshot_tree() -> dict[str, str]:
            tree: dict[str, str] = {}
            for path in sorted(self.state_dir.rglob("*")):
                if path.is_file():
                    tree[str(path.relative_to(self.state_dir))] = path.read_text(
                        encoding="utf-8", errors="replace"
                    )
            return tree

        before = snapshot_tree()
        for path in ("/", "/api/jobs", f"/api/jobs/{JOB_A}", "/api/jobs/latest"):
            self._get(path)
        self.assertEqual(snapshot_tree(), before)


if __name__ == "__main__":
    unittest.main()
