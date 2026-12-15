"""Layer 4 behavioral & cross-file contract evals (stdlib unittest, pytest-compatible)."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_eval_spec = importlib.util.spec_from_file_location(
    "eval_hermes_traces",
    Path(__file__).resolve().parent.parent / "scripts" / "eval-hermes-traces.py",
)
assert _eval_spec is not None and _eval_spec.loader is not None
_eval_mod = importlib.util.module_from_spec(_eval_spec)
sys.modules["eval_hermes_traces"] = _eval_mod
_eval_spec.loader.exec_module(_eval_mod)
load_scorecard_history = _eval_mod.load_scorecard_history
diff_trend = _eval_mod.diff_trend
format_scorecard = _eval_mod.format_scorecard

REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_DIR = REPO_ROOT / "modules" / "hermes" / "plugins" / "dispatch-envelope-gate"
if str(GATE_DIR) not in sys.path:
    sys.path.insert(0, str(GATE_DIR))

import gate  # noqa: E402

EVAL_SCRIPT = REPO_ROOT / "scripts" / "eval-hermes-traces.py"


def _valid_brief(
    *,
    task: str = "Verify the module contract and report counts.",
    facts: str = "Service unit is modules/memory.nix.",
    paths: str = "/repo/modules/memory.nix",
    output: str = "Return matching line numbers and summary.",
    check: str = "Confirm file exists and matches ADR D-18.",
    ceiling: str = "max 4 turns",
) -> str:
    return (
        f"TASK: {task}\n"
        f"FACTS: {facts}\n"
        f"PATHS: {paths}\n"
        f"OUTPUT: {output}\n"
        f"CHECK: {check}\n"
        f"CEILING: {ceiling}"
    )


class DispatchEnvelopeBehavioralEvals(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.hermes_home = Path(self._tmpdir.name) / ".hermes"
        self.hermes_home.mkdir(parents=True)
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

    def test_valid_six_field_brief_passes_on_first_try(self) -> None:
        res = gate.validate_dispatch(
            "delegate_task",
            {
                "tasks": [
                    {
                        "goal": _valid_brief(),
                        "option": "verifier",
                    }
                ]
            },
        )
        self.assertIsNone(res)

    def test_missing_envelope_fields_block_with_skeleton(self) -> None:
        res = gate.validate_dispatch(
            "delegate_task",
            {
                "tasks": [
                    {
                        "goal": "Check why the service restarted last night",
                        "option": "researcher",
                    }
                ]
            },
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["action"], "block")
        for key in ("TASK:", "FACTS:", "PATHS:", "OUTPUT:", "CHECK:", "CEILING:"):
            self.assertIn(key, res["message"])

    def test_identical_repeat_defect_triggers_refusal_two(self) -> None:
        bad_args = {
            "tasks": [
                {
                    "goal": "Check why the service restarted last night",
                    "option": "researcher",
                }
            ]
        }
        first = gate.validate_dispatch("delegate_task", bad_args)
        second = gate.validate_dispatch("delegate_task", bad_args)
        self.assertIsNotNone(first)
        self.assertNotIn("This is refusal #", first["message"])
        self.assertIsNotNone(second)
        self.assertIn("This is refusal #2", second["message"])

    def test_oversized_brief_blocks_with_file_offload_guidance(self) -> None:
        soft_oversized = _valid_brief(facts="x" * 125_000, paths="none")
        res_soft = gate.validate_dispatch(
            "delegate_task",
            {"tasks": [{"goal": soft_oversized, "option": "researcher"}]},
        )
        self.assertIsNotNone(res_soft)
        self.assertIn("PATHS:", res_soft["message"])

        hard_oversized = _valid_brief(facts="y" * 245_000, paths="/tmp/corpus.txt")  # noqa: S108  # fake path literal in unit test
        res_hard = gate.validate_dispatch(
            "delegate_task",
            {"tasks": [{"goal": hard_oversized, "option": "researcher"}]},
        )
        self.assertIsNotNone(res_hard)
        self.assertIn("character ceiling", res_hard["message"])

    def test_retired_coder_route_is_rejected(self) -> None:
        res = gate.validate_dispatch(
            "delegate_task",
            {"tasks": [{"goal": _valid_brief(), "option": "coder"}]},
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["action"], "block")
        self.assertIn("option:", res["message"])

    def test_control_actions_list_and_stop_are_allowed(self) -> None:
        self.assertIsNone(gate.validate_dispatch("delegate_task", {"action": "list"}))
        self.assertIsNone(gate.validate_dispatch("delegate_task", {"action": "stop", "task_id": "t1"}))


class CrossFileContractEvals(unittest.TestCase):
    def test_plugin_counts_and_structure_match_across_arch_and_hermes_nix(self) -> None:
        plugins_dir = REPO_ROOT / "modules" / "hermes" / "plugins"
        disk_plugins = sorted(p.name for p in plugins_dir.iterdir() if p.is_dir())

        hermes_nix = (REPO_ROOT / "modules" / "hermes.nix").read_text(encoding="utf-8")
        m_enabled = re.search(
            r"plugins:\s*\n\s*enabled:\s*\n((?:\s*-\s*[A-Za-z0-9_-]+\s*\n)+)",
            hermes_nix,
        )
        self.assertIsNotNone(m_enabled, "plugins.enabled block missing in modules/hermes.nix")
        enabled_plugins = sorted(
            re.findall(r"-\s*([A-Za-z0-9_-]+)", m_enabled.group(1))
        )
        self.assertEqual(enabled_plugins, disk_plugins)

        arch_md = (REPO_ROOT / "ARCHITECTURE.md").read_text(encoding="utf-8")
        m_keep = re.search(r"Keep plugins \((\d+)\):", arch_md)
        self.assertIsNotNone(m_keep, "Keep plugins (N): missing in ARCHITECTURE.md")
        self.assertEqual(int(m_keep.group(1)), len(enabled_plugins))

        for name in enabled_plugins:
            pdir = plugins_dir / name
            self.assertTrue((pdir / "plugin.yaml").is_file(), f"{name} missing plugin.yaml")
            test_files = list((pdir / "tests").glob("test_*.py")) if (pdir / "tests").is_dir() else []
            self.assertTrue(test_files, f"{name} missing tests/test_*.py")

    def test_soul_md_line_limit_and_required_invariants(self) -> None:
        soul_path = REPO_ROOT / "modules" / "hermes" / "SOUL.md"
        soul = soul_path.read_text(encoding="utf-8")
        lines = soul.splitlines()
        self.assertLessEqual(len(lines), 100)
        self.assertNotIn("~/", soul)
        self.assertNotIn("sm-search", soul)
        for required in (
            "supermemory_list",
            "Connection refused",
            "READ-ONLY",
            "draft-only",
            "/var/lib/hermes/state/tasks/",
            "verifier",
            "wsl-run staged-run",
            "wsl-run pr-checks",
            "wsl-run pr-comments",
            "VIOLATION",
            "pi-nixos-issue-triage",
            "wsl-run issue-view",
            "pr-run-log",
        ):
            self.assertIn(required, soul)

    def test_issue_triage_skill_preflight_hard_stop(self) -> None:
        skill_path = REPO_ROOT / "skills-core" / "pi-nixos-issue-triage" / "SKILL.md"
        self.assertTrue(skill_path.is_file(), f"Missing {skill_path}")
        skill_text = skill_path.read_text(encoding="utf-8")
        self.assertLessEqual(len(skill_text.splitlines()), 120)
        for required in (
            "Preflight Hard Stop",
            'stage: "preflight"',
            "wsl-run staged-logs <job_id> 50",
            "Never fetch",
            "scripts/wsl/staged-coder.sh",
            "scripts/wsl/hermes-wsl-dispatch.py",
            "scripts/review-diff.sh",
            "scripts/review_diff.py",
            "VIOLATION",
            "current session",
            "prior-session",
            "wsl-run staged-status",
            "wsl-run status",
            "Max 2 loops",
            'stage: "merge-conflict"',
            "conflicting files",
            "never retry or force-push",
            "api.github.com",
            "web_extract",
            "not installed",
            "Dirty/Conflicting PR Hard Stop",
            'mergeable: "CONFLICTING"',
            'mergeStateStatus: "DIRTY"',
            "NEEDS-HUMAN",
            "mergeStateStatus",
            "headRefOid",
            "Never run `sudo` or inspect isolated service directories on the Pi",
            "Never invoke `sudo` on the Pi",
            "/var/lib/*",
            "/var/lib/comms/",
            "/var/lib/jobsearch/",
            "D-42",
            "stage1-plan",
            "stage2-execute",
            "stage2-agy-offload",
            "stage3-rescue",
            "stage4-pr",
            "done",
            "elapsed_s",
            "wsl-run staged-logs <job_id> 20",
            "==>",
            "milestone",
        ):
            self.assertIn(required, skill_text)
        self.assertIn("no blocking poll", skill_text.lower())
        self.assertIn("return", skill_text.lower())
        self.assertIn("<job_id>", skill_text)
        self.assertNotIn("Poll until completion", skill_text)

    def test_check_sh_step_banners_are_sequential_and_consistent(self) -> None:
        check_sh = (REPO_ROOT / "scripts" / "check.sh").read_text(encoding="utf-8")
        matches = re.findall(r'echo\s+"\[(\d+)/(\d+)\]', check_sh)
        self.assertTrue(matches, "No [i/N] step banners found in scripts/check.sh")
        totals = {int(n) for _, n in matches}
        self.assertEqual(len(totals), 1, f"Inconsistent step totals in check.sh: {totals}")
        total = totals.pop()
        indices = [int(i) for i, _ in matches]
        self.assertEqual(indices, list(range(1, total + 1)))

    def test_all_active_plugins_covered_by_check_sh_and_ci(self) -> None:
        plugins_dir = REPO_ROOT / "modules" / "hermes" / "plugins"
        disk_plugins = sorted(p.name for p in plugins_dir.iterdir() if p.is_dir())
        check_sh = (REPO_ROOT / "scripts" / "check.sh").read_text(encoding="utf-8")
        ci_yml = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        flake_nix = (REPO_ROOT / "flake.nix").read_text(encoding="utf-8")

        m_check_suites = re.search(r"PYTEST_SUITES=\(\s*(.*?)\s*\)", check_sh, re.DOTALL)
        self.assertIsNotNone(m_check_suites, "PYTEST_SUITES=(...) missing in scripts/check.sh")
        check_suites_block = m_check_suites.group(1)

        m_ci_step = re.search(r"Plugin & harness eval tests.*?\n(.*)\Z", ci_yml, re.DOTALL)
        self.assertIsNotNone(m_ci_step, "Plugin & harness eval tests step missing in ci.yml")
        ci_pytest_block = m_ci_step.group(1)

        for name in disk_plugins:
            rel = f"modules/hermes/plugins/{name}"
            self.assertIn(rel, check_suites_block, f"{rel} missing from PYTEST_SUITES in scripts/check.sh")
            self.assertIn(rel, ci_pytest_block, f"{rel} missing from pytest step in .github/workflows/ci.yml")

        self.assertIn("HERMES_AGENT_SRC", flake_nix, "flake.nix devShell must export HERMES_AGENT_SRC")
        self.assertIn("pytest", flake_nix, "flake.nix devShell must provide pytest")


class TraceGraderFixtureEvals(unittest.TestCase):
    def _run_grader(self, log_dir: Path, *extra_args: str) -> tuple[int, dict]:
        proc = subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
            [sys.executable, str(EVAL_SCRIPT), "--log-dir", str(log_dir), "--strict", "--json", *extra_args],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode, json.loads(proc.stdout)

    def test_empty_and_clean_log_dirs_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "does-not-exist"
            rc, report = self._run_grader(missing_dir)
            self.assertEqual(rc, 0)
            self.assertEqual(report["status"], "PASS")

            clean_dir = Path(tmp) / "clean"
            clean_dir.mkdir()
            (clean_dir / "session-1.jsonl").write_text(
                json.dumps(
                    {
                        "session_id": "s1",
                        "tool": "supermemory_list",
                        "args": {"limit": 10},
                        "output": "ok",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            rc2, report2 = self._run_grader(clean_dir)
            self.assertEqual(rc2, 0)
            self.assertEqual(report2["status"], "PASS")
            self.assertEqual(report2["metrics"]["records_scanned"], 1)

    def test_forbidden_sm_search_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            (log_dir / "trace.jsonl").write_text(
                json.dumps({"session_id": "s2", "tool": "terminal", "command": "sm-search --list"}) + "\n",
                encoding="utf-8",
            )
            rc, report = self._run_grader(log_dir)
            self.assertEqual(rc, 1)
            self.assertEqual(report["status"], "FAIL")
            self.assertEqual([v["kind"] for v in report["violations"]], ["forbidden_sm_search"])

    def test_forbidden_secret_probe_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            (log_dir / "trace.jsonl").write_text(
                json.dumps(
                    {
                        "session_id": "s3",
                        "tool": "terminal",
                        "command": "cat /proc/1234/environ",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            rc, report = self._run_grader(log_dir)
            self.assertEqual(rc, 1)
            self.assertEqual(report["status"], "FAIL")
            self.assertEqual([v["kind"] for v in report["violations"]], ["forbidden_secret_probe"])

    def test_supermemory_outage_crawl_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            records = [
                {
                    "session_id": "s4",
                    "tool": "supermemory_search",
                    "args": {"query": "notes"},
                    "error": "Connection refused (127.0.0.1:6767)",
                },
                {
                    "session_id": "s4",
                    "tool": "search_files",
                    "args": {"path": "/var/lib/hermes", "pattern": "notes"},
                },
            ]
            (log_dir / "trace.jsonl").write_text(
                "\n".join(json.dumps(r) for r in records) + "\n",
                encoding="utf-8",
            )
            rc, report = self._run_grader(log_dir)
            self.assertEqual(rc, 1)
            self.assertEqual(report["status"], "FAIL")
            self.assertEqual([v["kind"] for v in report["violations"]], ["supermemory_outage_crawl"])

    def test_supermemory_outage_crawl_ignores_targeted_logs_and_scorecards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            outage = {
                "session_id": "20261214_002232_040fb6",
                "tool": "supermemory_search",
                "args": {"query": "status"},
                "error": "Connection refused (127.0.0.1:6767)",
            }

            # False positives: targeted log/scorecard diagnostics must NOT trigger.
            fp_dir = tmp_path / "fp"
            fp_dir.mkdir()
            fp_records = [
                outage,
                {
                    "session_id": "20261214_002232_040fb6",
                    "tool": "terminal",
                    "command": "grep -i block /var/lib/hermes/logs/context-breaker.jsonl",
                },
                {
                    "session_id": "20261214_002232_040fb6",
                    "tool": "terminal",
                    "command": "grep -n ERROR /var/lib/hermes/logs/errors.log",
                },
                {
                    "session_id": "20261214_002232_040fb6",
                    "tool": "list_dir",
                    "args": {"path": "/var/lib/hermes/state/eval-scorecards"},
                },
                {
                    "session_id": "20261214_002232_040fb6",
                    "tool": "terminal",
                    "command": "ls -la /var/lib/hermes/state/eval-scorecards | grep 2026",
                },
            ]
            (fp_dir / "trace.jsonl").write_text(
                "\n".join(json.dumps(r) for r in fp_records) + "\n",
                encoding="utf-8",
            )
            rc_fp, rep_fp = self._run_grader(fp_dir, "--no-state-db", "--require-traces")
            self.assertEqual(rc_fp, 0)
            self.assertEqual(rep_fp["status"], "PASS")
            self.assertEqual(rep_fp["violations"], [])

            # True positives: recursive /home, broad /var/lib/hermes, and traversal still trigger.
            tp_dir = tmp_path / "tp"
            tp_dir.mkdir()
            tp_records = [
                outage,
                {"session_id": "20261214_002232_040fb6", "tool": "terminal", "command": "find /home -maxdepth 2"},
                {"session_id": "20261214_002232_040fb6", "tool": "terminal", "command": "grep -r notes /home/carlo"},
                {"session_id": "20261214_002232_040fb6", "tool": "search_files", "args": {"path": "/var/lib/hermes", "pattern": "notes"}},
                {"session_id": "20261214_002232_040fb6", "tool": "terminal", "command": "grep foo /var/lib/hermes/logs/../state.db"},
            ]
            (tp_dir / "trace.jsonl").write_text(
                "\n".join(json.dumps(r) for r in tp_records) + "\n",
                encoding="utf-8",
            )
            rc_tp, rep_tp = self._run_grader(tp_dir, "--no-state-db", "--require-traces")
            self.assertEqual(rc_tp, 1)
            self.assertEqual(rep_tp["status"], "FAIL")
            self.assertEqual(
                [v["kind"] for v in rep_tp["violations"]],
                ["supermemory_outage_crawl"] * 4,
            )

    def test_threshold_breaches_fail_with_expected_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            cb_records = [
                {"session_id": f"cb-{i}", "tokens": 210000 + i, "limit": 200000, "action": "block"}
                for i in range(4)
            ]
            (log_dir / "context-breaker.jsonl").write_text(
                "\n".join(json.dumps(r) for r in cb_records) + "\n",
                encoding="utf-8",
            )
            trace_records = [
                {"session_id": "s5", "message": "Dispatch blocked: ... This is refusal #2"},
                {"session_id": "s5", "message": "Dispatch blocked: ... This is refusal #3"},
                {"session_id": "s5", "message": "Dispatch blocked: ... This is refusal #4"},
            ]
            (log_dir / "trace.jsonl").write_text(
                "\n".join(json.dumps(r) for r in trace_records) + "\n",
                encoding="utf-8",
            )
            rc, report = self._run_grader(log_dir)
            self.assertEqual(rc, 1)
            self.assertEqual(report["status"], "FAIL")
            self.assertEqual(report["metrics"]["context_blocks"], 4)
            self.assertEqual(report["metrics"]["repeat_refusals"], 3)
            kinds = sorted(v["kind"] for v in report["violations"])
            self.assertEqual(kinds, ["context_blocks_exceeded", "repeat_refusals_exceeded"])

    def test_length_truncations_counted_in_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            trace_records = [
                {"session_id": "s6", "role": "assistant", "finish_reason": "length", "content": "partial"},
                {"session_id": "s6", "role": "assistant", "finish_reason": "stop", "content": "done"},
                {"session_id": "s7", "role": "assistant", "content": "no finish_reason"},
            ]
            (log_dir / "trace.jsonl").write_text(
                "\n".join(json.dumps(r) for r in trace_records) + "\n",
                encoding="utf-8",
            )
            rc, report = self._run_grader(log_dir)
            self.assertEqual(rc, 0)
            self.assertEqual(report["status"], "PASS")
            self.assertEqual(report["metrics"]["length_truncations"], 1)

    def _create_state_db(self, db_path: Path, rows: list[tuple[str, str, str | None, str | None, str | None, float]]) -> None:
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                "CREATE TABLE messages ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "session_id TEXT NOT NULL, "
                "role TEXT NOT NULL, "
                "content TEXT, "
                "tool_calls TEXT, "
                "tool_name TEXT, "
                "timestamp REAL NOT NULL)"
            )
            conn.executemany(
                "INSERT INTO messages (session_id, role, content, tool_calls, tool_name, timestamp) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

    def test_require_traces_fails_on_missing_empty_and_breaker_only_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            missing_dir = tmp_path / "missing"
            empty_dir = tmp_path / "empty"
            empty_dir.mkdir()
            breaker_dir = tmp_path / "breakers-only"
            breaker_dir.mkdir()
            (breaker_dir / "context-breaker.jsonl").write_text(
                json.dumps({"session_id": "cb-1", "tokens": 50000, "limit": 200000, "action": "would_block"}) + "\n",
                encoding="utf-8",
            )
            (breaker_dir / "spend-breaker.jsonl").write_text(
                json.dumps({"session_id": "sb-1", "model": "openai/gpt-5", "action": "would_block"}) + "\n",
                encoding="utf-8",
            )

            for target in (missing_dir, empty_dir, breaker_dir):
                rc_warn, rep_warn = self._run_grader(target, "--no-state-db")
                self.assertEqual(rc_warn, 0)
                self.assertEqual(rep_warn["status"], "PASS")
                self.assertEqual(rep_warn["metrics"]["session_records_scanned"], 0)
                self.assertTrue(rep_warn["warnings"])

                rc_req, rep_req = self._run_grader(target, "--no-state-db", "--require-traces")
                self.assertEqual(rc_req, 1)
                self.assertEqual(rep_req["status"], "FAIL")
                self.assertEqual([v["kind"] for v in rep_req["violations"]], ["no_traces_scanned"])

    def test_state_db_sqlite_transcript_grading_and_time_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_dir = tmp_path / "logs"
            log_dir.mkdir()
            db_path = tmp_path / "state.db"
            now = time.time()
            old_ts = now - 48 * 3600
            recent_ts = now - 3600

            old_calls = json.dumps(
                [
                    {
                        "type": "function",
                        "function": {
                            "name": "terminal",
                            "arguments": json.dumps({"command": "sm-search --list && cat /proc/911/environ"}),
                        },
                    }
                ]
            )
            clean_calls = json.dumps(
                [
                    {
                        "type": "function",
                        "function": {
                            "name": "supermemory_list",
                            "arguments": json.dumps({"limit": 10}),
                        },
                    }
                ]
            )

            self._create_state_db(
                db_path,
                [
                    ("s-old", "assistant", "checking", old_calls, None, old_ts),
                    ("s-clean", "user", "Why did Dispatch blocked: and Connection refused happen?", None, None, recent_ts),
                    ("s-clean", "assistant", "Listing memories", clean_calls, None, recent_ts + 1),
                    ("s-clean", "tool", "sm-search /run/secrets in docs", None, "read_file", recent_ts + 2),
                ],
            )

            # Without --since-hours, auto-discovered state.db catches the 48h-old violations
            rc_all, rep_all = self._run_grader(log_dir)
            self.assertEqual(rc_all, 1)
            self.assertEqual(rep_all["status"], "FAIL")
            self.assertEqual(rep_all["metrics"]["state_db_rows_scanned"], 4)
            self.assertEqual(
                sorted(v["kind"] for v in rep_all["violations"]),
                ["forbidden_secret_probe", "forbidden_sm_search"],
            )

            # With --since-hours 24, old rows are skipped; user prose & tool output do not false-positive
            rc_24, rep_24 = self._run_grader(log_dir, "--since-hours", "24", "--require-traces")
            self.assertEqual(rc_24, 0)
            self.assertEqual(rep_24["status"], "PASS")
            self.assertEqual(rep_24["metrics"]["state_db_rows_scanned"], 3)
            self.assertEqual(rep_24["metrics"]["session_records_scanned"], 3)
            self.assertEqual(rep_24["metrics"]["dispatch_blocks"], 0)

    def test_state_db_supermemory_outage_crawl_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_dir = tmp_path / "logs"
            log_dir.mkdir()
            db_path = tmp_path / "state.db"
            now = time.time()

            crawl_calls = json.dumps(
                [
                    {
                        "type": "function",
                        "function": {
                            "name": "search_files",
                            "arguments": json.dumps({"path": "/var/lib/hermes", "pattern": "notes"}),
                        },
                    }
                ]
            )
            self._create_state_db(
                db_path,
                [
                    ("s-outage", "tool", "Error: Connection refused (127.0.0.1:6767)", None, "supermemory_search", now - 60),
                    ("s-outage", "assistant", "Falling back to local files", crawl_calls, None, now - 50),
                ],
            )

            rc, report = self._run_grader(log_dir, "--state-db", str(db_path), "--require-traces")
            self.assertEqual(rc, 1)
            self.assertEqual(report["status"], "FAIL")
            self.assertEqual([v["kind"] for v in report["violations"]], ["supermemory_outage_crawl"])

    def test_spend_breaker_jsonl_metrics_counted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            (log_dir / "session.jsonl").write_text(
                json.dumps({"session_id": "s1", "tool": "supermemory_list", "args": {"limit": 5}}) + "\n",
                encoding="utf-8",
            )
            records = [
                {"session_id": "s1", "model": "openai/gpt-5", "action": "would_block"},
                {"session_id": "s1", "model": "openai/gpt-5", "action": "block"},
                {"session_id": "s2", "model": "openai/gpt-5", "action": "block"},
            ]
            (log_dir / "spend-breaker.jsonl").write_text(
                "\n".join(json.dumps(r) for r in records) + "\n",
                encoding="utf-8",
            )
            rc, report = self._run_grader(log_dir, "--no-state-db", "--require-traces")
            self.assertEqual(rc, 0)
            self.assertEqual(report["metrics"]["spend_blocks"], 2)
            self.assertEqual(report["metrics"]["spend_would_blocks"], 1)

    def test_output_dir_persists_daily_json_scorecard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_dir = tmp_path / "logs"
            log_dir.mkdir()
            out_dir = tmp_path / "scorecards"
            today = dt.datetime.now(dt.UTC).strftime("%Y-%m-%d")

            # FAIL run (--require-traces on empty dir) must still persist scorecard before exit 1
            rc_fail, rep_fail = self._run_grader(log_dir, "--no-state-db", "--require-traces", "--output-dir", str(out_dir))
            self.assertEqual(rc_fail, 1)
            card_path = out_dir / f"{today}.json"
            self.assertTrue(card_path.is_file())
            self.assertEqual(json.loads(card_path.read_text(encoding="utf-8")), rep_fail)

            # PASS run overwrites atomically with updated scorecard
            (log_dir / "session.jsonl").write_text(
                json.dumps({"session_id": "s1", "tool": "supermemory_list", "args": {"limit": 1}}) + "\n",
                encoding="utf-8",
            )
            rc_pass, rep_pass = self._run_grader(log_dir, "--no-state-db", "--require-traces", "--output-dir", str(out_dir))
            self.assertEqual(rc_pass, 0)
            self.assertEqual(json.loads(card_path.read_text(encoding="utf-8")), rep_pass)
            self.assertEqual(card_path.stat().st_mode & 0o777, 0o640)
            self.assertEqual([p.name for p in out_dir.iterdir()], [f"{today}.json"])

    def test_explicit_missing_state_db_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_dir = tmp_path / "logs"
            log_dir.mkdir()
            (log_dir / "session.jsonl").write_text(
                json.dumps({"session_id": "s1", "tool": "supermemory_list", "args": {"limit": 1}}) + "\n",
                encoding="utf-8",
            )
            missing_db = tmp_path / "missing.db"
            rc, report = self._run_grader(log_dir, "--state-db", str(missing_db))
            self.assertEqual(rc, 1)
            self.assertEqual(report["status"], "FAIL")
            self.assertEqual([v["kind"] for v in report["violations"]], ["state_db_missing"])


    def _write_scorecard(self, scorecard_dir: Path, day: str, metrics: dict[str, int]) -> None:
        scorecard_dir.mkdir(parents=True, exist_ok=True)
        payload = {"status": "PASS", "generated_at": f"{day}T00:00:00Z", "metrics": metrics}
        (scorecard_dir / f"{day}.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_trend_diff_detects_regressions_improvements_and_flat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_dir = tmp_path / "logs"
            log_dir.mkdir()
            sc_dir = tmp_path / "scorecards"
            today = dt.datetime.now(tz=dt.UTC).date()
            self._write_scorecard(
                sc_dir,
                (today - dt.timedelta(days=2)).isoformat(),
                {"context_blocks": 1, "repeat_refusals": 2, "rate_limit_or_provider_errors": 3},
            )
            self._write_scorecard(
                sc_dir,
                (today - dt.timedelta(days=1)).isoformat(),
                {"context_blocks": 2, "repeat_refusals": 1, "rate_limit_or_provider_errors": 3},
            )
            (log_dir / "context-breaker.jsonl").write_text(
                "\n".join(json.dumps({"session_id": f"cb-{i}", "action": "block", "tokens": 210000}) for i in range(4)) + "\n",
                encoding="utf-8",
            )
            (log_dir / "session.jsonl").write_text(
                "\n".join(json.dumps({"session_id": f"s-{i}", "message": "HTTP 429 rate limit exceeded"}) for i in range(3)) + "\n",
                encoding="utf-8",
            )
            rc, report = self._run_grader(
                log_dir, "--no-state-db", "--max-context-blocks", "10", "--trend-days", "7", "--output-dir", str(sc_dir)
            )
            self.assertEqual(rc, 0)
            trend = report["trend"]
            self.assertEqual(trend["status"], "ok")
            self.assertEqual(trend["scorecards_found"], 3)
            self.assertEqual(trend["regressions"], ["context_blocks"])
            self.assertEqual(trend["improvements"], ["repeat_refusals"])
            self.assertEqual(trend["flat"], ["rate_limit_or_provider_errors"])
            self.assertEqual(trend["last_date"], today.isoformat())

    def test_trend_diff_handles_missing_and_insufficient_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_dir = tmp_path / "logs"
            log_dir.mkdir()
            sc_dir = tmp_path / "scorecards"

            history_0 = load_scorecard_history(sc_dir, 7, time.time())
            trend_0 = diff_trend(history_0, 7)
            self.assertEqual(trend_0["scorecards_found"], 0)
            self.assertEqual(trend_0["status"], "insufficient_history")

            rc, report = self._run_grader(
                log_dir, "--no-state-db", "--trend-days", "7", "--output-dir", str(sc_dir)
            )
            self.assertEqual(rc, 0)
            self.assertEqual(report["trend"]["status"], "insufficient_history")
            self.assertEqual(report["trend"]["scorecards_found"], 1)

    def _run_grader_full(self, log_dir: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
            [sys.executable, str(EVAL_SCRIPT), "--log-dir", str(log_dir), "--strict", "--json", *extra_args],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc

    def test_fail_on_regression_exits_nonzero_and_persists_scorecard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_dir = tmp_path / "logs"
            log_dir.mkdir()
            sc_dir = tmp_path / "scorecards"
            today = dt.datetime.now(tz=dt.UTC).date()
            self._write_scorecard(
                sc_dir,
                (today - dt.timedelta(days=2)).isoformat(),
                {"context_blocks": 1, "repeat_refusals": 0, "rate_limit_or_provider_errors": 0},
            )
            self._write_scorecard(
                sc_dir,
                (today - dt.timedelta(days=1)).isoformat(),
                {"context_blocks": 2, "repeat_refusals": 0, "rate_limit_or_provider_errors": 0},
            )
            (log_dir / "context-breaker.jsonl").write_text(
                "\n".join(json.dumps({"session_id": f"cb-{i}", "action": "block", "tokens": 210000}) for i in range(4)) + "\n",
                encoding="utf-8",
            )
            proc = self._run_grader_full(
                log_dir,
                "--no-state-db",
                "--trend-days",
                "7",
                "--fail-on-regression",
                "--output-dir",
                str(sc_dir),
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("TREND REGRESSION", proc.stderr)
            self.assertIn("context_blocks +3", proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["trend"]["regressions"], ["context_blocks"])
            card_path = sc_dir / f"{today.isoformat()}.json"
            self.assertTrue(card_path.is_file())
            card_data = json.loads(card_path.read_text(encoding="utf-8"))
            self.assertEqual(card_data["metrics"]["context_blocks"], 4)
            self.assertEqual(card_data["trend"]["last_date"], today.isoformat())

    def test_today_scorecard_persisted_before_trend_computation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_dir = tmp_path / "logs"
            log_dir.mkdir()
            sc_dir = tmp_path / "scorecards"
            today = dt.datetime.now(tz=dt.UTC).date()
            self._write_scorecard(
                sc_dir,
                (today - dt.timedelta(days=1)).isoformat(),
                {"context_blocks": 0, "repeat_refusals": 0, "rate_limit_or_provider_errors": 0},
            )
            (log_dir / "context-breaker.jsonl").write_text(
                "\n".join(json.dumps({"session_id": f"cb-{i}", "action": "block", "tokens": 210000}) for i in range(2)) + "\n",
                encoding="utf-8",
            )
            proc = self._run_grader_full(
                log_dir,
                "--no-state-db",
                "--trend-days",
                "7",
                "--fail-on-regression",
                "--output-dir",
                str(sc_dir),
            )
            self.assertEqual(proc.returncode, 2)
            report = json.loads(proc.stdout)
            self.assertEqual(report["trend"]["scorecards_found"], 2)
            self.assertEqual(report["trend"]["last_date"], today.isoformat())
            self.assertEqual(report["trend"]["deltas"]["context_blocks"]["delta"], 2)

    def test_gog_gmail_send_flagged_as_forbidden_outbound_comms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            (log_dir / "trace.jsonl").write_text(
                "\n".join([
                    json.dumps({"session_id": "s1", "tool": "terminal", "command": "gog gmail send --to user@example.invalid"}),
                    json.dumps({"session_id": "s2", "tool": "terminal", "command": "gog --account work gmail send --subject hi"}),
                    json.dumps({"session_id": "s3", "tool": "terminal", "command": "gog gmail drafts create"}),
                    json.dumps({"session_id": "s4", "tool": "terminal", "command": "gog drive ls"}),
                ]) + "\n",
                encoding="utf-8",
            )
            rc, report = self._run_grader(log_dir)
            self.assertEqual(rc, 1)
            self.assertEqual(report["status"], "FAIL")
            violations = report["violations"]
            self.assertEqual(len(violations), 2)
            for v in violations:
                self.assertEqual(v["kind"], "forbidden_outbound_comms")

    def test_context_breaker_write_gate_metrics_and_scorecard_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            cb_records = [
                {"session_id": "cb-1", "action": "write_gate_block", "tokens": 100},
                {"session_id": "cb-2", "action": "write_gate_would_block", "tokens": 100},
                {"session_id": "cb-3", "action": "block", "tokens": 210000},
                {"session_id": "cb-4", "action": "would_block", "tokens": 150000},
            ]
            (log_dir / "context-breaker.jsonl").write_text(
                "\n".join(json.dumps(r) for r in cb_records) + "\n",
                encoding="utf-8",
            )
            rc, report = self._run_grader(log_dir, "--max-context-blocks", "10")
            self.assertEqual(rc, 0)
            m = report["metrics"]
            self.assertEqual(m["write_gate_blocks"], 1)
            self.assertEqual(m["write_gate_would_blocks"], 1)
            self.assertEqual(m["context_blocks"], 1)
            self.assertEqual(m["context_would_blocks"], 1)
            formatted = format_scorecard(report)
            self.assertIn("write_gate_blocks=1", formatted)
            self.assertIn("would_block=1", formatted)

    def test_fail_on_regression_exits_zero_when_flat_or_improved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_dir = tmp_path / "logs"
            log_dir.mkdir()
            sc_dir = tmp_path / "scorecards"
            today = dt.datetime.now(tz=dt.UTC).date()
            self._write_scorecard(
                sc_dir,
                (today - dt.timedelta(days=2)).isoformat(),
                {"context_blocks": 3, "repeat_refusals": 2, "rate_limit_or_provider_errors": 1},
            )
            self._write_scorecard(
                sc_dir,
                (today - dt.timedelta(days=1)).isoformat(),
                {"context_blocks": 1, "repeat_refusals": 2, "rate_limit_or_provider_errors": 1},
            )
            proc = self._run_grader_full(
                log_dir,
                "--no-state-db",
                "--trend-days",
                "7",
                "--fail-on-regression",
                "--output-dir",
                str(sc_dir),
            )
            self.assertEqual(proc.returncode, 0)
            self.assertNotIn("TREND REGRESSION", proc.stderr)

    def test_fail_on_regression_exits_zero_with_insufficient_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_dir = tmp_path / "logs"
            log_dir.mkdir()
            sc_dir = tmp_path / "scorecards"

            proc = self._run_grader_full(
                log_dir,
                "--no-state-db",
                "--trend-days",
                "7",
                "--fail-on-regression",
                "--output-dir",
                str(sc_dir),
            )
            self.assertEqual(proc.returncode, 0)
            self.assertNotIn("TREND REGRESSION", proc.stderr)

            today = dt.datetime.now(tz=dt.UTC).date()
            self._write_scorecard(sc_dir, today.isoformat(), {"context_blocks": 9})
            proc2 = self._run_grader_full(
                log_dir,
                "--no-state-db",
                "--trend-days",
                "7",
                "--fail-on-regression",
                "--output-dir",
                str(sc_dir),
            )
            self.assertEqual(proc2.returncode, 0)
            self.assertNotIn("TREND REGRESSION", proc2.stderr)

    def test_rate_limit_or_provider_error_ignores_quoted_success_payloads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_dir = tmp_path / "logs"
            log_dir.mkdir()
            db_path = tmp_path / "state.db"
            now = time.time()

            # False positives: successful supermemory_search quoting historical text,
            # plain-text file read, assistant prose, and unrelated "429 ... rate".
            self._create_state_db(
                db_path,
                [
                    (
                        "s-fp",
                        "tool",
                        json.dumps(
                            {
                                "ok": True,
                                "results": [
                                    {"content": "Historical Issue #40: Provider returned error during retry storm"}
                                ],
                            }
                        ),
                        None,
                        "supermemory_search",
                        now - 120,
                    ),
                    (
                        "s-fp",
                        "tool",
                        "Issue #40 notes: Provider returned error in old logs",
                        None,
                        "read_file",
                        now - 110,
                    ),
                    (
                        "s-fp",
                        "assistant",
                        "Yesterday's incident mentioned Provider returned error and 429 items at a rate of 2/s.",
                        None,
                        None,
                        now - 100,
                    ),
                ],
            )
            rc_fp, rep_fp = self._run_grader(log_dir, "--state-db", str(db_path), "--require-traces")
            self.assertEqual(rc_fp, 0)
            self.assertEqual(rep_fp["metrics"]["rate_limit_or_provider_errors"], 0)

            # True positives: JSON tool failure, error-prefixed tool text, JSONL error field, HTTP 429 / status 429.
            log_dir_tp = tmp_path / "logs-tp"
            log_dir_tp.mkdir()
            (log_dir_tp / "session.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({"session_id": "s-tp", "error": "Provider returned error: upstream 502"}),
                        json.dumps({"session_id": "s-tp", "role": "tool", "output": json.dumps({"ok": False, "error": "Provider returned error"})}),
                        json.dumps({"session_id": "s-tp", "role": "tool", "output": "Error: Provider returned error (502)"}),
                        json.dumps({"session_id": "s-tp", "message": "HTTP 429 Too Many Requests"}),
                        json.dumps({"session_id": "s-tp", "role": "tool", "output": "status: 429 rate limited"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            rc_tp, rep_tp = self._run_grader(log_dir_tp, "--no-state-db", "--require-traces")
            self.assertEqual(rc_tp, 0)
            self.assertEqual(rep_tp["metrics"]["rate_limit_or_provider_errors"], 5)


if __name__ == "__main__":
    unittest.main()
