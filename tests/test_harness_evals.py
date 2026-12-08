"""Layer 4 behavioral & cross-file contract evals (stdlib unittest, pytest-compatible)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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

        hard_oversized = _valid_brief(facts="y" * 245_000, paths="/tmp/corpus.txt")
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
        ):
            self.assertIn(required, soul)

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
        proc = subprocess.run(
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


if __name__ == "__main__":
    unittest.main()
