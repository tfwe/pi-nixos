"""Unit and smoke tests for scripts/review-diff.sh (stdlib unittest, pytest-compatible)."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
REVIEW_SCRIPT = REPO_ROOT / "scripts" / "review-diff.sh"


def _has_git_head(repo: Path) -> bool:
    if not (repo / ".git").exists():
        return False
    proc = subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "HEAD"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
        ["git", "-C", str(repo), *args],  # noqa: S607  # fixed system binary resolved on PATH
        capture_output=True,
        text=True,
        check=True,
    )


def _init_temp_repo(root: Path) -> None:
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "user.email", "test@example.invalid")

    (root / "ARCHITECTURE.md").write_text(
        "# ARCH\n\nCompact living constitution.\n",
        encoding="utf-8",
    )
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "DECISIONS.md").write_text(
        "# DECISIONS\n\n| ID | Decision |\n| :--- | :--- |\n| **D-01** | One |\n| **D-02** | Two |\n",
        encoding="utf-8",
    )
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "check.sh").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
    (root / "modules" / "hermes").mkdir(parents=True, exist_ok=True)
    (root / "modules" / "hermes" / "SOUL.md").write_text("# SOUL\nKeep lean.\n", encoding="utf-8")
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "tests" / "test_harness_evals.py").write_text("# evals\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "init")
    _git(root, "checkout", "-b", "feat/test")


class ReviewDiffTests(unittest.TestCase):
    def _run_review(
        self, *args: str, env_overrides: dict[str, str | None] | None = None
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        if env_overrides:
            for k, v in env_overrides.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v
        return subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
            [str(REVIEW_SCRIPT), *args],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )

    def test_clean_diff_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "README.md").write_text("Updated docs\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs")

            proc = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("ALL CHECKS PASSED", proc.stdout)

    def test_duplicate_or_gap_adr_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "docs" / "DECISIONS.md").write_text(
                "# DECISIONS\n\n| **D-01** | One |\n| **D-03** | Three |\n",
                encoding="utf-8",
            )
            _git(repo, "add", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "bad adr gap")

            proc = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc.returncode, 1)
            self.assertIn("FAIL adr-numbering", proc.stdout)

            (repo / "docs" / "DECISIONS.md").write_text(
                "# DECISIONS\n\n| **D-01** | One |\n| **D-01** | Dup |\n",
                encoding="utf-8",
            )
            _git(repo, "add", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "bad adr dup")
            proc2 = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc2.returncode, 1)
            self.assertIn("FAIL adr-numbering", proc2.stdout)

    def test_new_adr_row_length_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            _git(repo, "checkout", "main")
            long_existing = "| **D-02** | " + ("E" * 950) + " | Why | Alt | Enf |\n"
            (repo / "docs" / "DECISIONS.md").write_text(
                "# DECISIONS\n\n| **D-01** | One | Why | Alt | Enf |\n" + long_existing,
                encoding="utf-8",
            )
            _git(repo, "add", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "existing long D-02")

            _git(repo, "checkout", "-B", "feat/test")
            (repo / "README.md").write_text("ok\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "existing long row passes")
            proc_ok = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)

            # In-place edit of existing D-02 (<= base_max) stays allowed by adr-numbering
            cur_dec = (repo / "docs" / "DECISIONS.md").read_text(encoding="utf-8")
            (repo / "docs" / "DECISIONS.md").write_text(
                cur_dec.replace("| **D-02** | ", "| **D-02** | edited "),
                encoding="utf-8",
            )
            _git(repo, "add", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "in-place edit of long D-02")
            proc_inplace = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc_inplace.returncode, 0, proc_inplace.stdout + proc_inplace.stderr)

            # Concise new D-03 (<= 900 chars) passes
            with (repo / "docs" / "DECISIONS.md").open("a", encoding="utf-8") as fh:
                fh.write("| **D-03** | Concise new ADR | Why | Alt | Enf |\n")
            _git(repo, "add", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "concise new D-03")
            proc_concise = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc_concise.returncode, 0, proc_concise.stdout + proc_concise.stderr)

            # Oversized new D-03 (> 900 chars) fails
            cur_dec2 = (repo / "docs" / "DECISIONS.md").read_text(encoding="utf-8")
            (repo / "docs" / "DECISIONS.md").write_text(
                cur_dec2.replace("| **D-03** | Concise new ADR", "| **D-03** | " + ("N" * 950)),
                encoding="utf-8",
            )
            _git(repo, "add", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "oversized new D-03")
            proc_fail = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc_fail.returncode, 1)
            self.assertIn("FAIL adr-numbering", proc_fail.stdout)
            self.assertIn("D-03", proc_fail.stdout)

    def test_adr_numbering_legacy_fallback_and_duplicate_guard(self) -> None:
        # Legacy base:ARCHITECTURE.md -> PR docs/DECISIONS.md fallback grandfathers existing long rows
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            _git(repo, "checkout", "main")
            _git(repo, "rm", "-f", "docs/DECISIONS.md")
            long_d02 = "| **D-02** | " + ("E" * 950) + " | Why | Alt | Enf |\n"
            (repo / "ARCHITECTURE.md").write_text(
                "# ARCH\n\n| **D-01** | One | Why | Alt | Enf |\n" + long_d02,
                encoding="utf-8",
            )
            _git(repo, "add", "ARCHITECTURE.md")
            _git(repo, "commit", "-m", "legacy arch on main")

            _git(repo, "checkout", "-B", "feat/test")
            (repo / "ARCHITECTURE.md").write_text("# ARCH\n\nCompact.\n", encoding="utf-8")
            (repo / "docs").mkdir(parents=True, exist_ok=True)
            (repo / "docs" / "DECISIONS.md").write_text(
                "# DECISIONS\n\n| **D-01** | One | Why | Alt | Enf |\n"
                + long_d02
                + "| **D-03** | Concise D-03 | Why | Alt | Enf |\n",
                encoding="utf-8",
            )
            _git(repo, "add", "ARCHITECTURE.md", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "split with concise D-03")
            proc_ok = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)

            # Duplicating a **D-NN** ledger row back into ARCHITECTURE.md fails
            (repo / "ARCHITECTURE.md").write_text(
                "# ARCH\n\n| **D-01** | Dup |\n", encoding="utf-8"
            )
            _git(repo, "add", "ARCHITECTURE.md")
            _git(repo, "commit", "-m", "duplicate ledger row in ARCHITECTURE.md")
            proc_dup = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc_dup.returncode, 1)
            self.assertIn("FAIL adr-numbering", proc_dup.stdout)

        # Base without any ADR rows does not retroactively fail historical rows
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            _git(repo, "checkout", "main")
            _git(repo, "rm", "-f", "docs/DECISIONS.md")
            (repo / "ARCHITECTURE.md").write_text("# ARCH\n\nNo rows yet.\n", encoding="utf-8")
            _git(repo, "add", "ARCHITECTURE.md")
            _git(repo, "commit", "-m", "base without adr rows")

            _git(repo, "checkout", "-B", "feat/test")
            (repo / "docs").mkdir(parents=True, exist_ok=True)
            (repo / "docs" / "DECISIONS.md").write_text(
                "# DECISIONS\n\n| **D-01** | " + ("H" * 950) + " | Why | Alt | Enf |\n",
                encoding="utf-8",
            )
            _git(repo, "add", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "seed decisions")
            proc_seed = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc_seed.returncode, 0, proc_seed.stdout + proc_seed.stderr)

    def test_systemd_unit_requires_check_sh_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "modules" / "demo.nix").write_text(
                "{ ... }: {\n  systemd.services.demo-unit = {\n    description = \"Demo\";\n  };\n}\n",
                encoding="utf-8",
            )
            _git(repo, "add", "modules/demo.nix")
            _git(repo, "commit", "-m", "add demo unit without check")

            proc_fail = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc_fail.returncode, 1)
            self.assertIn("FAIL systemd-unit-coverage", proc_fail.stdout)
            self.assertIn("demo-unit", proc_fail.stdout)

            (repo / "scripts" / "check.sh").write_text(
                "#!/usr/bin/env bash\n# demo-unit\n",
                encoding="utf-8",
            )
            _git(repo, "add", "scripts/check.sh")
            _git(repo, "commit", "-m", "cover demo-unit in check.sh")

            proc_pass = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc_pass.returncode, 0, proc_pass.stdout + proc_pass.stderr)

    def test_soul_edit_requires_eval_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "modules" / "hermes" / "SOUL.md").write_text(
                "# SOUL\nUpdated rule.\n",
                encoding="utf-8",
            )
            _git(repo, "add", "modules/hermes/SOUL.md")
            _git(repo, "commit", "-m", "edit soul only")

            proc_fail = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc_fail.returncode, 1)
            self.assertIn("FAIL soul-skills-sync", proc_fail.stdout)

            (repo / "tests" / "test_harness_evals.py").write_text("# updated evals\n", encoding="utf-8")
            _git(repo, "add", "tests/test_harness_evals.py")
            _git(repo, "commit", "-m", "sync evals")

            proc_pass = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc_pass.returncode, 0, proc_pass.stdout + proc_pass.stderr)

    def test_tier1_hygiene_blocks_synthetic_leaks_and_allows_annotations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            fake_ip = "100." + "100.1.2"
            (repo / "notes.md").write_text(f"node={fake_ip}\n", encoding="utf-8")
            _git(repo, "add", "notes.md")
            _git(repo, "commit", "-m", "leak ip")

            proc_ip = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc_ip.returncode, 1)
            self.assertIn("FAIL tier1-hygiene", proc_ip.stdout)

            fake_tok = "tskey" + "-auth-example"
            (repo / "notes.md").write_text(f"token={fake_tok}\n", encoding="utf-8")
            _git(repo, "add", "notes.md")
            _git(repo, "commit", "-m", "leak token")

            proc_tok = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc_tok.returncode, 1)
            self.assertIn("FAIL tier1-hygiene", proc_tok.stdout)

            (repo / "notes.md").write_text(
                f"cidr=100.64.0.0/10\nexample={fake_ip} # allow-net-id\n",
                encoding="utf-8",
            )
            _git(repo, "add", "notes.md")
            _git(repo, "commit", "-m", "allowlisted")

            proc_ok = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)

    def test_new_script_requires_test_reference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "scripts" / "new-tool.py").write_text("print('hi')\n", encoding="utf-8")
            _git(repo, "add", "scripts/new-tool.py")
            _git(repo, "commit", "-m", "add script")

            proc_fail = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc_fail.returncode, 1)
            self.assertIn("FAIL new-scripts-tests", proc_fail.stdout)

            (repo / "tests" / "test_new_tool.py").write_text("# tests new-tool.py\n", encoding="utf-8")
            _git(repo, "add", "tests/test_new_tool.py")
            _git(repo, "commit", "-m", "add test")

            proc_pass = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc_pass.returncode, 0, proc_pass.stdout + proc_pass.stderr)

    def test_print_review_prompt_emits_checklist_and_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "README.md").write_text("Prompt check\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs")

            proc = self._run_review(
                "--repo", str(repo), "--base", "main", "--head", "HEAD", "--print-review-prompt"
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Fresh-Context Read-Only Semantic Diff Review", proc.stdout)
            self.assertIn("Cross-file consistency", proc.stdout)
            self.assertIn("README.md", proc.stdout)

    def test_semantic_missing_credentials_fail_closed_and_opt_in_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "README.md").write_text("Semantic cred check\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs")

            proc_fail = self._run_review(
                "--repo",
                str(repo),
                "--base",
                "main",
                "--head",
                "HEAD",
                "--semantic",
                env_overrides={"OPENROUTER_API_KEY": None},
            )
            self.assertEqual(proc_fail.returncode, 1)
            self.assertIn("FAIL semantic: missing credential env var OPENROUTER_API_KEY", proc_fail.stderr)

            proc_skip = self._run_review(
                "--repo",
                str(repo),
                "--base",
                "main",
                "--head",
                "HEAD",
                "--semantic",
                "--allow-missing-credentials",
                env_overrides={"OPENROUTER_API_KEY": None},
            )
            self.assertEqual(proc_skip.returncode, 0, proc_skip.stderr)
            self.assertIn("SKIP semantic: missing credential env var OPENROUTER_API_KEY", proc_skip.stdout)

    def _run_with_mock_server(
        self,
        repo: Path,
        response_content: str,
        *,
        extra_args: tuple[str, ...] = (),
    ) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
        captured: list[dict[str, Any]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8")
                captured.append(json.loads(body))
                payload = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": response_content,
                                }
                            }
                        ]
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            proc = self._run_review(
                "--repo",
                str(repo),
                "--base",
                "main",
                "--head",
                "HEAD",
                "--semantic",
                "--base-url",
                f"http://127.0.0.1:{port}/v1",
                "--model",
                "mock/reviewer",
                *extra_args,
                env_overrides={"OPENROUTER_API_KEY": "test-mock-key"},
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        return proc, captured

    def test_semantic_pass_prompt_assembly_and_read_only_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "README.md").write_text("Clean change\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "clean docs")

            mock_json = json.dumps(
                {
                    "verdict": "PASS",
                    "summary": "All 5 checklist items satisfied.",
                    "findings": [],
                }
            )
            proc, captured = self._run_with_mock_server(repo, f"```json\n{mock_json}\n```")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("semantic PASS: All 5 checklist items satisfied.", proc.stdout)
            self.assertEqual(len(captured), 1)
            req = captured[0]
            self.assertNotIn("tools", req)
            self.assertEqual(req["model"], "mock/reviewer")
            user_prompt = req["messages"][1]["content"]
            self.assertIn("Fresh-Context Read-Only Semantic Diff Review", user_prompt)
            self.assertIn("Cross-file consistency", user_prompt)
            self.assertIn("README.md", user_prompt)

    def test_semantic_violation_emits_file_line_findings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "modules" / "demo.nix").write_text("{ }: {}\n", encoding="utf-8")
            _git(repo, "add", "modules/demo.nix")
            _git(repo, "commit", "-m", "add demo")

            mock_json = json.dumps(
                {
                    "verdict": "VIOLATION",
                    "summary": "Missing check.sh ratchet.",
                    "findings": [
                        {
                            "file": "modules/demo.nix",
                            "line": 1,
                            "severity": "error",
                            "message": "New module lacks check.sh assertion",
                        }
                    ],
                }
            )
            proc, _ = self._run_with_mock_server(repo, mock_json)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("semantic VIOLATION: Missing check.sh ratchet.", proc.stdout)
            self.assertIn("modules/demo.nix:1: [error] New module lacks check.sh assertion", proc.stdout)

    def test_semantic_format_json_emits_structured_findings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "modules" / "demo.nix").write_text("{ }: {}\n", encoding="utf-8")
            _git(repo, "add", "modules/demo.nix")
            _git(repo, "commit", "-m", "add demo")

            mock_json = json.dumps(
                {
                    "verdict": "VIOLATION",
                    "summary": "Missing check.sh ratchet.",
                    "findings": [
                        {
                            "file": "modules/demo.nix",
                            "line": 1,
                            "severity": "error",
                            "message": "New module lacks check.sh assertion",
                            "rule": "D-26",
                            "checklist_item": "3",
                            "remediation": "Add a demo-unit assertion to scripts/check.sh",
                        }
                    ],
                }
            )
            proc, _ = self._run_with_mock_server(repo, mock_json, extra_args=("--format", "json"))
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["verdict"], "VIOLATION")
            self.assertEqual(len(payload["findings"]), 1)
            finding = payload["findings"][0]
            self.assertEqual(finding["file"], "modules/demo.nix")
            self.assertEqual(finding["line"], 1)
            self.assertEqual(finding["severity"], "error")
            self.assertEqual(finding["message"], "New module lacks check.sh assertion")
            self.assertEqual(finding["rule"], "D-26")
            self.assertEqual(finding["checklist_item"], "3")
            self.assertEqual(finding["remediation"], "Add a demo-unit assertion to scripts/check.sh")

            # Legacy --json alias must behave identically.
            proc_legacy, _ = self._run_with_mock_server(repo, mock_json, extra_args=("--json",))
            self.assertEqual(proc_legacy.returncode, 1)
            self.assertEqual(json.loads(proc_legacy.stdout)["verdict"], "VIOLATION")

    def test_semantic_emit_remediation_on_violation_and_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "modules" / "demo.nix").write_text("{ }: {}\n", encoding="utf-8")
            _git(repo, "add", "modules/demo.nix")
            _git(repo, "commit", "-m", "add demo")
            remediation_path = Path(tmp) / "remediation.json"

            mock_json = json.dumps(
                {
                    "verdict": "VIOLATION",
                    "summary": "Missing check.sh ratchet.",
                    "findings": [
                        {
                            "file": "modules/demo.nix",
                            "line": 1,
                            "severity": "error",
                            "message": "New module lacks check.sh assertion",
                            "remediation": "Add a demo-unit assertion to scripts/check.sh",
                        }
                    ],
                }
            )
            proc, _ = self._run_with_mock_server(
                repo, mock_json, extra_args=("--emit-remediation", str(remediation_path))
            )
            self.assertEqual(proc.returncode, 1)
            self.assertTrue(remediation_path.exists())
            payload = json.loads(remediation_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["verdict"], "VIOLATION")
            self.assertEqual(payload["retry_policy"]["max_auto_remediation_retries"], 1)
            self.assertEqual(len(payload["findings"]), 1)
            self.assertEqual(payload["findings"][0]["file"], "modules/demo.nix")
            self.assertEqual(payload["findings"][0]["line"], 1)
            self.assertIn("remediation", payload["findings"][0])
            self.assertIn("remediation written to", proc.stdout)

            # PASS verdict: remediation file must NOT be written (clean no-op).
            pass_json = json.dumps({"verdict": "PASS", "summary": "All clear.", "findings": []})
            pass_path = Path(tmp) / "should-not-exist.json"
            proc_pass, _ = self._run_with_mock_server(
                repo, pass_json, extra_args=("--emit-remediation", str(pass_path))
            )
            self.assertEqual(proc_pass.returncode, 0, proc_pass.stdout + proc_pass.stderr)
            self.assertFalse(pass_path.exists())

    def test_semantic_allow_missing_credentials_with_json_and_remediation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "README.md").write_text("Semantic cred check\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs")
            remediation_path = Path(tmp) / "remediation.json"

            proc = self._run_review(
                "--repo",
                str(repo),
                "--base",
                "main",
                "--head",
                "HEAD",
                "--semantic",
                "--allow-missing-credentials",
                "--format",
                "json",
                "--emit-remediation",
                str(remediation_path),
                env_overrides={"OPENROUTER_API_KEY": None},
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["verdict"], "SKIP")
            self.assertEqual(payload["findings"], [])
            self.assertFalse(remediation_path.exists())

    def test_semantic_partial_and_string_findings_normalized_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "README.md").write_text("Partial findings\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs")

            mock_json = json.dumps(
                {
                    "verdict": "VIOLATION",
                    "summary": "Mixed finding shapes.",
                    "findings": [
                        {"file": "a.nix", "message": "no line or severity"},
                        {"file": "b.nix", "line": "12", "severity": "warning", "message": "string line"},
                        "bare string finding",
                        {"file": "c.nix", "line": 3, "severity": "error", "message": "", "remediation": "  "},
                    ],
                }
            )
            proc, _ = self._run_with_mock_server(repo, mock_json, extra_args=("--format", "json"))
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            findings = payload["findings"]
            self.assertEqual(len(findings), 4)
            self.assertIsNone(findings[0]["line"])
            self.assertEqual(findings[0]["severity"], "error")
            self.assertEqual(findings[1]["line"], 12)
            self.assertEqual(findings[2]["file"], "<unknown>")
            self.assertEqual(findings[2]["message"], "bare string finding")
            self.assertNotIn("remediation", findings[3])

    def test_semantic_json_error_shape_and_remediation_requires_semantic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "README.md").write_text("Bad output\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs")

            # Malformed reviewer JSON with --format json still fails closed (exit 1, ERROR shape).
            proc, _ = self._run_with_mock_server(repo, "not valid json", extra_args=("--format", "json"))
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["verdict"], "ERROR")

            # --emit-remediation without --semantic is a setup error (exit 1).
            proc2 = self._run_review(
                "--repo",
                str(repo),
                "--base",
                "main",
                "--head",
                "HEAD",
                "--emit-remediation",
                str(Path(tmp) / "r.json"),
            )
            self.assertEqual(proc2.returncode, 1)
            self.assertIn("--emit-remediation requires --semantic", proc2.stderr)

    def test_semantic_malformed_response_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "README.md").write_text("Bad model output\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs")

            proc, _ = self._run_with_mock_server(repo, "not valid json")
            self.assertEqual(proc.returncode, 1)
            self.assertIn("FAIL semantic:", proc.stderr)

    def test_smoke_on_live_repo_head(self) -> None:
        if not _has_git_head(REPO_ROOT):
            self.skipTest("REPO_ROOT is not a git checkout (no HEAD)")
        proc = self._run_review("--repo", str(REPO_ROOT), "--base", "HEAD", "--head", "HEAD")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("ALL CHECKS PASSED", proc.stdout)

    def test_non_git_directory_fails_closed_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = self._run_review("--repo", tmp, "--base", "HEAD", "--head", "HEAD")
            self.assertEqual(proc.returncode, 1)
            self.assertIn("Base git ref not found: HEAD", proc.stdout + proc.stderr)


class SemanticReviewConfigTests(unittest.TestCase):
    """Ensure review-diff semantic defaults stay off gpt-oss-20b and include diff polarity rules."""

    def test_default_model_and_diff_polarity_rules(self) -> None:
        script = (REPO_ROOT / "scripts" / "review_diff.py").read_text(encoding="utf-8")
        self.assertIn('DEFAULT_MODEL = "anthropic/claude-haiku-5.5"', script)
        self.assertIn('"deepseek/deepseek-v4.1-flash"', script)
        self.assertIn('DEFAULT_ESCALATION_MODEL = "anthropic/claude-sonnet-5.5"', script)
        self.assertNotIn('DEFAULT_MODEL = "openai/gpt-oss-20b"', script)
        self.assertNotIn('DEFAULT_MODEL = "google/gemma-4-31b-it:free"', script)
        self.assertIn("Unified diff polarity rules:", script)
        self.assertIn("REMOVED by this PR", script)
        self.assertIn("Deterministic CI boundary:", script)

    def test_ci_semantic_review_blocks_violation_only(self) -> None:
        ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertNotIn("continue-on-error: true", ci_yml)
        self.assertIn('if [ "$rc" -eq 2 ]; then', ci_yml)
        self.assertIn("Semantic review: NEEDS-HUMAN", ci_yml)
        self.assertIn('exit "$rc"', ci_yml)



class _SequenceServerMixin:
    """Shared local HTTP mock server returning scripted status/JSON responses."""

    def _run_with_sequence_server(
        self,
        repo: Path,
        responses: list[tuple[int, dict[str, object]]],
        extra_args: tuple[str, ...] = (),
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        import http.server
        import threading

        requested_models: list[str] = []
        idx = {"n": 0}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                body = json.loads(raw)
                requested_models.append(str(body.get("model", "")))
                pos = min(idx["n"], len(responses) - 1)
                idx["n"] += 1
                status, payload = responses[pos]
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args: object) -> None:
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            env = dict(os.environ)
            env["OPENROUTER_API_KEY"] = "test-key"
            proc = subprocess.run(  # noqa: S603 - repo-owned test script
                [
                    str(REVIEW_SCRIPT),
                    "--repo",
                    str(repo),
                    "--base",
                    "main",
                    "--head",
                    "HEAD",
                    "--semantic",
                    "--base-url",
                    f"http://127.0.0.1:{port}/v1",
                    "--format",
                    "json",
                    *extra_args,
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        return proc, requested_models


class SemanticReviewFallbackTests(_SequenceServerMixin, unittest.TestCase):
    """Verify transient 429/5xx model fallback and non-retryable 401 fail-fast."""

    def test_default_fallback_models_use_haiku_floor(self) -> None:
        script = (REPO_ROOT / "scripts" / "review_diff.py").read_text(encoding="utf-8")
        self.assertIn('"anthropic/claude-haiku-5.5"', script)
        self.assertNotIn('"openrouter/free"', script)

    def test_semantic_falls_back_on_empty_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "README.md").write_text("Empty content fallback\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs")

            pass_content = json.dumps({"verdict": "PASS", "summary": "Clean diff.", "findings": []})
            proc, models = self._run_with_sequence_server(
                repo,
                [
                    (200, {"choices": [{"message": {"content": ""}}]}),
                    (200, {"choices": [{"message": {"content": pass_content}}]}),
                ],
                extra_args=(
                    "--model",
                    "google/gemma-4-31b-it:free",
                    "--fallback-models",
                    "anthropic/claude-haiku-5.5",
                ),
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(
                models,
                ["google/gemma-4-31b-it:free", "anthropic/claude-haiku-5.5"],
            )
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["verdict"], "PASS")
            self.assertEqual(payload["model_used"], "anthropic/claude-haiku-5.5")

    def test_semantic_falls_back_on_429_to_paid_floor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "README.md").write_text("Fallback test\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs")

            pass_content = json.dumps({"verdict": "PASS", "summary": "Clean diff.", "findings": []})
            proc, models = self._run_with_sequence_server(
                repo,
                [
                    (429, {"error": {"message": "rate limited", "code": 429}}),
                    (503, {"error": {"message": "upstream unavailable", "code": 503}}),
                    (200, {"choices": [{"message": {"content": pass_content}}]}),
                ],
                extra_args=(
                    "--model",
                    "google/gemma-4-31b-it:free",
                    "--fallback-models",
                    "openrouter/free,anthropic/claude-haiku-5.5",
                ),
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(
                models,
                [
                    "google/gemma-4-31b-it:free",
                    "openrouter/free",
                    "anthropic/claude-haiku-5.5",
                ],
            )
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["verdict"], "PASS")
            self.assertEqual(payload["model_used"], "anthropic/claude-haiku-5.5")

    def test_semantic_does_not_fallback_on_401(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "README.md").write_text("Auth failure test\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs")

            proc, models = self._run_with_sequence_server(
                repo,
                [(401, {"error": {"message": "unauthorized", "code": 401}})],
                extra_args=(
                    "--model",
                    "google/gemma-4-31b-it:free",
                    "--fallback-models",
                    "openrouter/free,anthropic/claude-haiku-5.5",
                ),
            )
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(models, ["google/gemma-4-31b-it:free"])
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["verdict"], "ERROR")

    def test_semantic_falls_back_on_unparseable_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "README.md").write_text("Unparseable JSON fallback\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs")

            pass_content = json.dumps({"verdict": "PASS", "summary": "Clean diff.", "findings": []})
            proc, models = self._run_with_sequence_server(
                repo,
                [
                    (200, {"choices": [{"message": {"content": "not json"}}]}),
                    (200, {"choices": [{"message": {"content": pass_content}}]}),
                ],
                extra_args=(
                    "--model",
                    "google/gemma-4-31b-it:free",
                    "--fallback-models",
                    "anthropic/claude-haiku-5.5",
                ),
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(
                models,
                ["google/gemma-4-31b-it:free", "anthropic/claude-haiku-5.5"],
            )
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["verdict"], "PASS")
            self.assertEqual(payload["model_used"], "anthropic/claude-haiku-5.5")

    def test_semantic_falls_back_on_malformed_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "README.md").write_text("Malformed payload fallback\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs")

            pass_content = json.dumps({"verdict": "PASS", "summary": "Clean diff.", "findings": []})
            proc, models = self._run_with_sequence_server(
                repo,
                [
                    (200, {"choices": []}),
                    (200, {"choices": [{"message": {"content": pass_content}}]}),
                ],
                extra_args=(
                    "--model",
                    "google/gemma-4-31b-it:free",
                    "--fallback-models",
                    "anthropic/claude-haiku-5.5",
                ),
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(
                models,
                ["google/gemma-4-31b-it:free", "anthropic/claude-haiku-5.5"],
            )
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["verdict"], "PASS")
            self.assertEqual(payload["model_used"], "anthropic/claude-haiku-5.5")


def _write_five_col_architecture(
    repo: Path,
    rows: list[tuple[str, str, str, str, str]],
    *,
    cut_line: str = "- **Cut permanently (do not reintroduce):** `writer-route-gate`, `sync.sh`",
) -> None:
    lines = [
        "# ARCHITECTURE.md",
        "",
        "| ID | Decision | Why | Rejected Alternative(s) | Enforcement |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    for adr_id, decision, why, rejected, enforcement in rows:
        lines.append(f"| **{adr_id}** | {decision} | {why} | {rejected} | {enforcement} |")
    lines.extend(["", "## 4. Target Scope: Keep vs. Cut (Stages 1-3)", "", cut_line, ""])
    (repo / "ARCHITECTURE.md").write_text("\n".join(lines), encoding="utf-8")


def _write_split_constitution(
    repo: Path,
    rows: list[tuple[str, str, str, str, str]],
    *,
    arch_note: str = "Compact living constitution.",
    cut_line: str = "- **Cut permanently (do not reintroduce):** `writer-route-gate`, `sync.sh`",
) -> None:
    arch_lines = [
        "# ARCHITECTURE.md",
        "",
        arch_note,
        "",
        "## 4. Target Scope: Keep vs. Cut (Stages 1-3)",
        "",
        cut_line,
        "",
    ]
    (repo / "ARCHITECTURE.md").write_text("\n".join(arch_lines), encoding="utf-8")

    dec_lines = [
        "# DECISIONS.md",
        "",
        "| ID | Decision | Why | Rejected Alternative(s) | Enforcement |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    for adr_id, decision, why, rejected, enforcement in rows:
        dec_lines.append(f"| **{adr_id}** | {decision} | {why} | {rejected} | {enforcement} |")
    (repo / "docs").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "DECISIONS.md").write_text("\n".join(dec_lines) + "\n", encoding="utf-8")


class ConstitutionGatekeeperTests(unittest.TestCase):
    """Offline tests for base-ref Constitution Gatekeeper, ADR filtering, and Tier A/B escalation."""

    def _run_review(
        self, *args: str, env_overrides: dict[str, str | None] | None = None
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        if env_overrides:
            for k, v in env_overrides.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v
        return subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
            [str(REVIEW_SCRIPT), *args],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )

    def _run_with_mock_server(
        self,
        repo: Path,
        response_content: str,
        *,
        extra_args: tuple[str, ...] = (),
    ) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
        captured: list[dict[str, Any]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8")
                captured.append(json.loads(body))
                payload = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": response_content,
                                }
                            }
                        ]
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            proc = self._run_review(
                "--repo",
                str(repo),
                "--base",
                "main",
                "--head",
                "HEAD",
                "--semantic",
                "--base-url",
                f"http://127.0.0.1:{port}/v1",
                "--model",
                "mock/reviewer",
                *extra_args,
                env_overrides={"OPENROUTER_API_KEY": "test-mock-key"},
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
        return proc, captured

    def test_constitution_loaded_from_base_ref_not_working_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            _git(repo, "checkout", "main")
            _write_split_constitution(
                repo,
                [
                    ("D-01", "BASE_SENTINEL_RULE", "Reason", "BASE_REJECTED_OPT", "check.sh"),
                    ("D-02", "Mainline kernel", "Cache", "nixos-hardware", "check.sh"),
                ],
                arch_note="BASE_ARCH_BODY_MARKER",
                cut_line="- **Cut permanently (do not reintroduce):** `BASE_CUT_SENTINEL`",
            )
            _git(repo, "add", "ARCHITECTURE.md", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "split constitution on main")

            _git(repo, "checkout", "-B", "feat/test")
            _write_split_constitution(
                repo,
                [("D-01", "POISONED_BRANCH_RULE", "Reason", "POISONED_REJECTED", "check.sh")],
                arch_note="POISONED_ARCH_BODY",
                cut_line="- **Cut permanently (do not reintroduce):** `POISONED_CUT`",
            )
            _git(repo, "add", "ARCHITECTURE.md", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "mutate constitution on feature branch")
            (repo / "ARCHITECTURE.md").write_text("UNCOMMITTED_POISON_TREE\n", encoding="utf-8")
            (repo / "docs" / "DECISIONS.md").write_text("UNCOMMITTED_POISON_DECISIONS\n", encoding="utf-8")

            proc = self._run_review(
                "--repo", str(repo), "--base", "main", "--head", "HEAD", "--print-review-prompt"
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            prompt = proc.stdout
            const_start = prompt.index("## Base-Branch Constitution (main:ARCHITECTURE.md + main:docs/DECISIONS.md)")
            const_end = prompt.index("## Changed Files")
            const_section = prompt[const_start:const_end]
            self.assertIn("BASE_ARCH_BODY_MARKER", const_section)
            self.assertIn("BASE_SENTINEL_RULE", const_section)
            self.assertIn("BASE_CUT_SENTINEL", const_section)
            self.assertNotIn("POISONED_ARCH_BODY", const_section)
            self.assertNotIn("POISONED_BRANCH_RULE", const_section)
            self.assertNotIn("POISONED_CUT", const_section)
            self.assertNotIn("UNCOMMITTED_POISON_TREE", const_section)
            self.assertNotIn("UNCOMMITTED_POISON_DECISIONS", const_section)

    def test_constitution_compact_budget_and_path_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            _git(repo, "checkout", "main")
            rows: list[tuple[str, str, str, str, str]] = [
                ("D-01", "Core rule " + ("A" * 200) + " CORE_TAIL_MARKER", "Why", "CORE_REJ_TAIL", "check.sh"),
                (
                    "D-10",
                    "Special module rule in modules/special_mod.nix " + ("B" * 200) + " ROUTED_TAIL_MARKER",
                    "Why",
                    "ROUTED_REJ_TAIL",
                    "modules/special_mod.nix",
                ),
            ]
            for idx in range(11, 74):
                rows.append(
                    (
                        f"D-{idx:02d}",
                        f"Unrelated ADR {idx} " + ("X" * 350) + f" UNREL_TAIL_{idx}",
                        "Why",
                        "Rej " + ("Y" * 200) + f" UNREL_REJ_{idx}",
                        "check.sh",
                    )
                )
            rows.append(
                (
                    "D-74",
                    "Recent rule for modules/special_mod.nix RECENT_D74_MARKER",
                    "Why",
                    "RECENT_D74_REJ",
                    "modules/special_mod.nix",
                )
            )
            _write_split_constitution(repo, rows)
            _git(repo, "add", "ARCHITECTURE.md", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "large split constitution")

            _git(repo, "checkout", "-B", "feat/test")
            (repo / "modules" / "special_mod.nix").write_text("{ }: {}\n", encoding="utf-8")
            _git(repo, "add", "modules/special_mod.nix")
            _git(repo, "commit", "-m", "touch special module")

            proc = self._run_review(
                "--repo", str(repo), "--base", "main", "--head", "HEAD", "--print-review-prompt"
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            prompt = proc.stdout
            const_start = prompt.index("## Base-Branch Constitution (main:ARCHITECTURE.md + main:docs/DECISIONS.md)")
            const_end = prompt.index("## Changed Files")
            const_section = prompt[const_start:const_end].strip()
            self.assertLessEqual(len(const_section), 20_000)
            self.assertIn("CORE_TAIL_MARKER", const_section)
            self.assertIn("ROUTED_TAIL_MARKER", const_section)
            self.assertIn("RECENT_D74_MARKER", const_section)
            self.assertNotIn("### Other ADRs (Compact)", const_section)
            self.assertNotIn("UNREL_TAIL_11", const_section)
            self.assertNotIn("UNREL_REJ_11", const_section)
            self.assertNotIn("constitution truncated to budget", const_section)

    def test_constitution_base_fallback_when_decisions_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            _git(repo, "checkout", "main")
            _git(repo, "rm", "-f", "docs/DECISIONS.md")
            rows: list[tuple[str, str, str, str, str]] = [
                ("D-01", "Legacy core rule LEGACY_CORE_MARKER", "Why", "Alt", "check.sh"),
                ("D-10", "Legacy routed modules/special_mod.nix LEGACY_ROUTED_MARKER", "Why", "Alt", "modules/special_mod.nix"),
            ]
            for idx in range(11, 71):
                rows.append((f"D-{idx:02d}", f"Unrelated legacy ADR {idx}", "Why", "Alt", "check.sh"))
            _write_five_col_architecture(
                repo,
                rows,
                cut_line="- **Cut permanently (do not reintroduce):** `LEGACY_CUT_MARKER`",
            )
            _git(repo, "add", "ARCHITECTURE.md")
            _git(repo, "commit", "-m", "legacy pre-split main")

            _git(repo, "checkout", "-B", "feat/test")
            (repo / "modules" / "special_mod.nix").write_text("{ }: {}\n", encoding="utf-8")
            _git(repo, "add", "modules/special_mod.nix")
            _git(repo, "commit", "-m", "touch special module")

            prompt_proc = self._run_review(
                "--repo", str(repo), "--base", "main", "--head", "HEAD", "--print-review-prompt"
            )
            self.assertEqual(prompt_proc.returncode, 0, prompt_proc.stderr)
            prompt = prompt_proc.stdout
            const_start = prompt.index("## Base-Branch Constitution (main:ARCHITECTURE.md)")
            const_end = prompt.index("## Changed Files")
            const_section = prompt[const_start:const_end]
            self.assertIn("LEGACY_CORE_MARKER", const_section)
            self.assertIn("LEGACY_ROUTED_MARKER", const_section)
            self.assertIn("LEGACY_CUT_MARKER", const_section)
            self.assertNotIn("### Other ADRs (Compact)", const_section)

            mock_d50 = json.dumps(
                {
                    "verdict": "VIOLATION",
                    "summary": "Violates D-50.",
                    "findings": [
                        {
                            "file": "modules/special_mod.nix",
                            "line": 1,
                            "severity": "error",
                            "adr_id": "D-50",
                            "confidence": "high",
                            "message": "Violates D-50",
                            "remediation": "Fix D-50",
                        }
                    ],
                }
            )
            proc, _ = self._run_with_mock_server(repo, mock_d50, extra_args=("--format", "json"))
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["findings"][0]["adr_id"], "D-50")

    def test_constitution_core_dedup_newest_first_packing_and_routing_precision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            _git(repo, "checkout", "main")
            arch_body = (
                "# ARCHITECTURE.md\n\n"
                "| Ref | Constitutional Invariant | Enforcement |\n"
                "| :--- | :--- | :--- |\n"
                "| D-01 | Summarized core rule. | check.sh |\n\n"
                "## 4. Target Scope: Keep vs. Cut (Stages 1-3)\n\n"
                "- **Cut permanently (do not reintroduce):** `sync.sh`\n"
            )
            (repo / "ARCHITECTURE.md").write_text(arch_body, encoding="utf-8")
            rows: list[tuple[str, str, str, str, str]] = [
                ("D-01", "DUP_CORE_MARKER full D-01 row", "Why", "Alt", "check.sh"),
                ("D-02", "NON_SUMMARIZED_CORE_MARKER", "Why", "Alt", "check.sh"),
                ("D-28", "Plugin context-breaker/__init__.py CB_MARKER", "Why", "Alt", "context-breaker"),
                ("D-29", "Concept mentions hermes and flake and scripts/check.sh NON_ROUTE_MARKER", "Why", "Alt", "scripts/check.sh"),
            ]
            for idx in range(30, 68):
                rows.append(
                    (
                        f"D-{idx:02d}",
                        f"Old matched modules/hermes.nix ADR {idx} " + ("M" * 450) + f" OLD_HERMES_{idx}",
                        "Why",
                        "Alt",
                        "modules/hermes.nix",
                    )
                )
            rows.append(
                ("D-68", "Plugin local-supermemory rule LSM_MARKER", "Why", "Alt", "local-supermemory"),
            )
            rows.append(
                (
                    "D-70",
                    "Newest modules/hermes.nix rule NEWEST_D70_MARKER",
                    "Why",
                    "Alt",
                    "modules/hermes.nix",
                )
            )
            dec_lines = [
                "# DECISIONS.md",
                "",
                "| ID | Decision | Why | Rejected Alternative(s) | Enforcement |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ]
            for aid, dec, why, rej, enf in rows:
                dec_lines.append(f"| **{aid}** | {dec} | {why} | {rej} | {enf} |")
            (repo / "docs" / "DECISIONS.md").write_text("\n".join(dec_lines) + "\n", encoding="utf-8")
            _git(repo, "add", "ARCHITECTURE.md", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "dedup and routing base")

            _git(repo, "checkout", "-B", "feat/test")
            plugin_init = repo / "modules" / "hermes" / "plugins" / "local-supermemory" / "__init__.py"
            plugin_init.parent.mkdir(parents=True, exist_ok=True)
            plugin_init.write_text("# lsm\n", encoding="utf-8")
            (repo / "modules" / "hermes.nix").write_text("{ }: {}\n", encoding="utf-8")
            (repo / "scripts" / "check.sh").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
            (repo / "flake.lock").write_text("{}\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "touch plugin init, hermes.nix, check.sh, flake.lock")

            proc = self._run_review(
                "--repo", str(repo), "--base", "main", "--head", "HEAD", "--print-review-prompt"
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            prompt = proc.stdout
            const_start = prompt.index("## Base-Branch Constitution (main:ARCHITECTURE.md + main:docs/DECISIONS.md)")
            const_end = prompt.index("## Changed Files")
            const_section = prompt[const_start:const_end].strip()
            self.assertLessEqual(len(const_section), 20_000)
            self.assertNotIn("DUP_CORE_MARKER", const_section)
            self.assertIn("NON_SUMMARIZED_CORE_MARKER", const_section)
            self.assertIn("LSM_MARKER", const_section)
            self.assertNotIn("CB_MARKER", const_section)
            self.assertNotIn("NON_ROUTE_MARKER", const_section)
            self.assertIn("NEWEST_D70_MARKER", const_section)
            self.assertNotIn("OLD_HERMES_30", const_section)
            self.assertIn("older ADR(s) omitted to budget", const_section)

    def test_constitution_oversized_arch_and_absent_arch_edges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            _git(repo, "checkout", "main")
            _write_split_constitution(
                repo,
                [("D-01", "CORE_OVERSIZED_ADR", "Why", "Alt", "check.sh")],
                arch_note="OVERSIZED_ARCH_MARKER " + ("Z" * 16_000),
                cut_line="- **Cut permanently (do not reintroduce):** `OVERSIZED_CUT_MARKER`",
            )
            _git(repo, "add", "ARCHITECTURE.md", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "oversized arch")

            _git(repo, "checkout", "-B", "feat/test")
            (repo / "README.md").write_text("edit\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs edit")

            proc = self._run_review(
                "--repo", str(repo), "--base", "main", "--head", "HEAD", "--print-review-prompt"
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            prompt = proc.stdout
            const_start = prompt.index("## Base-Branch Constitution (main:ARCHITECTURE.md + main:docs/DECISIONS.md)")
            const_end = prompt.index("## Changed Files")
            const_section = prompt[const_start:const_end]
            self.assertNotIn("OVERSIZED_ARCH_MARKER", const_section)
            self.assertIn("OVERSIZED_CUT_MARKER", const_section)
            self.assertIn("CORE_OVERSIZED_ADR", const_section)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            _git(repo, "checkout", "main")
            _git(repo, "rm", "-f", "ARCHITECTURE.md")
            (repo / "docs" / "DECISIONS.md").write_text(
                "# DECISIONS\n\n| **D-15** | Non-core rule | Why | Alt | other.nix |\n",
                encoding="utf-8",
            )
            _git(repo, "add", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "decisions only")

            _git(repo, "checkout", "-B", "feat/test")
            (repo / "README.md").write_text("edit\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs edit")

            proc_prompt = self._run_review(
                "--repo", str(repo), "--base", "main", "--head", "HEAD", "--print-review-prompt"
            )
            self.assertEqual(proc_prompt.returncode, 0, proc_prompt.stderr)
            self.assertNotIn("## Base-Branch Constitution", proc_prompt.stdout)

            mock_d15 = json.dumps(
                {
                    "verdict": "VIOLATION",
                    "summary": "Valid D-15.",
                    "findings": [
                        {
                            "file": "README.md",
                            "line": 1,
                            "severity": "error",
                            "adr_id": "D-15",
                            "confidence": "high",
                            "message": "Violates D-15",
                            "remediation": "Fix D-15",
                        }
                    ],
                }
            )
            proc_sem, _ = self._run_with_mock_server(repo, mock_d15, extra_args=("--format", "json"))
            self.assertEqual(proc_sem.returncode, 1)
            self.assertEqual(json.loads(proc_sem.stdout)["findings"][0]["adr_id"], "D-15")

    def test_semantic_violation_cites_adr_and_writes_remediation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            _git(repo, "checkout", "main")
            _write_split_constitution(
                repo,
                [
                    ("D-01", "Remote builds", "RAM", "Native builds", "check.sh"),
                    ("D-02", "Cached mainline kernel", "Cache", "nixos-hardware", "check.sh"),
                ],
            )
            _git(repo, "add", "ARCHITECTURE.md", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "split constitution")

            _git(repo, "checkout", "-B", "feat/test")
            (repo / "modules" / "demo.nix").write_text("{ }: {}\n", encoding="utf-8")
            _git(repo, "add", "modules/demo.nix")
            _git(repo, "commit", "-m", "demo edit")

            mock_json = json.dumps(
                {
                    "verdict": "VIOLATION",
                    "summary": "Reintroduced nixos-hardware.",
                    "findings": [
                        {
                            "file": "modules/demo.nix",
                            "line": 1,
                            "severity": "error",
                            "adr_id": "D-02",
                            "confidence": "high",
                            "message": "Imports banned nixos-hardware",
                            "remediation": "Remove nixos-hardware import",
                        }
                    ],
                }
            )
            remediation_path = Path(tmp) / "remediation.json"
            proc_txt, _ = self._run_with_mock_server(
                repo, mock_json, extra_args=("--emit-remediation", str(remediation_path))
            )
            self.assertEqual(proc_txt.returncode, 1)
            self.assertIn("semantic VIOLATION [D-02]: Reintroduced nixos-hardware.", proc_txt.stdout)
            self.assertIn("modules/demo.nix:1: [error] [D-02] Imports banned nixos-hardware", proc_txt.stdout)
            self.assertTrue(remediation_path.exists())

            proc_json, _ = self._run_with_mock_server(
                repo, mock_json, extra_args=("--format", "json")
            )
            self.assertEqual(proc_json.returncode, 1)
            payload = json.loads(proc_json.stdout)
            self.assertEqual(payload["verdict"], "VIOLATION")
            self.assertFalse(payload["needs_human"])
            self.assertEqual(payload["protected_paths"], [])
            self.assertEqual(payload["findings"][0]["adr_id"], "D-02")
            self.assertEqual(payload["findings"][0]["confidence"], "high")

    def test_semantic_hallucinated_adr_id_downgraded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            _git(repo, "checkout", "main")
            _write_split_constitution(
                repo,
                [
                    ("D-01", "Remote builds", "RAM", "Native builds", "check.sh"),
                    ("D-25", "Non-core ledger rule", "Why", "Alt", "other.nix"),
                ],
            )
            _git(repo, "add", "ARCHITECTURE.md", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "split constitution")

            _git(repo, "checkout", "-B", "feat/test")
            (repo / "README.md").write_text("Docs edit\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs")

            hallucinated_only = json.dumps(
                {
                    "verdict": "VIOLATION",
                    "summary": "Invented ADR violation.",
                    "findings": [
                        {
                            "file": "README.md",
                            "line": 1,
                            "severity": "error",
                            "adr_id": "D-99",
                            "confidence": "medium",
                            "message": "Violates non-existent ADR",
                            "remediation": "None",
                        }
                    ],
                }
            )
            rem_path = Path(tmp) / "rem-hallucinated.json"
            proc, _ = self._run_with_mock_server(
                repo,
                hallucinated_only,
                extra_args=("--format", "json", "--emit-remediation", str(rem_path)),
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertFalse(rem_path.exists())
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["verdict"], "NEEDS-HUMAN")
            self.assertNotIn("adr_id", payload["findings"][0])
            self.assertEqual(payload["findings"][0]["severity"], "warning")
            self.assertIn("(unverified ADR citation stripped)", payload["findings"][0]["message"])

            mixed = json.dumps(
                {
                    "verdict": "VIOLATION",
                    "summary": "One real, one hallucinated.",
                    "findings": [
                        {
                            "file": "README.md",
                            "line": 1,
                            "severity": "error",
                            "adr_id": "D-99",
                            "message": "Fake ADR",
                        },
                        {
                            "file": "README.md",
                            "line": 2,
                            "severity": "error",
                            "adr_id": "D-01",
                            "message": "Real D-01 error",
                            "remediation": "Fix D-01",
                        },
                    ],
                }
            )
            proc_mixed, _ = self._run_with_mock_server(
                repo, mixed, extra_args=("--format", "json")
            )
            self.assertEqual(proc_mixed.returncode, 1)
            mixed_payload = json.loads(proc_mixed.stdout)
            self.assertEqual(mixed_payload["verdict"], "VIOLATION")
            self.assertNotIn("adr_id", mixed_payload["findings"][0])
            self.assertEqual(mixed_payload["findings"][0]["severity"], "warning")
            self.assertEqual(mixed_payload["findings"][1]["adr_id"], "D-01")
            self.assertEqual(mixed_payload["findings"][1]["severity"], "error")

            # Unrendered valid ADR D-25 in split docs/DECISIONS.md must not be stripped
            prompt_out = self._run_review(
                "--repo", str(repo), "--base", "main", "--head", "HEAD", "--print-review-prompt"
            )
            self.assertEqual(prompt_out.returncode, 0, prompt_out.stderr)
            self.assertNotIn("Non-core ledger rule", prompt_out.stdout)
            unrendered_valid = json.dumps(
                {
                    "verdict": "VIOLATION",
                    "summary": "Valid unrendered D-25.",
                    "findings": [
                        {
                            "file": "README.md",
                            "line": 1,
                            "severity": "error",
                            "adr_id": "D-25",
                            "confidence": "high",
                            "message": "Violates D-25",
                            "remediation": "Fix D-25",
                        }
                    ],
                }
            )
            proc_d25, _ = self._run_with_mock_server(
                repo, unrendered_valid, extra_args=("--format", "json")
            )
            self.assertEqual(proc_d25.returncode, 1)
            d25_payload = json.loads(proc_d25.stdout)
            self.assertEqual(d25_payload["findings"][0]["adr_id"], "D-25")
            self.assertEqual(d25_payload["findings"][0]["severity"], "error")
            self.assertNotIn("unverified ADR citation stripped", d25_payload["findings"][0]["message"])

    def test_needs_human_tier_a_and_tier_b_classification(self) -> None:
        pass_mock = json.dumps({"verdict": "PASS", "summary": "Looks clean.", "findings": []})

        # 1a. Tier A custody path (.sops.yaml) -> escalates to NEEDS-HUMAN (exit 2)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / ".sops.yaml").write_text("creation_rules: []\n", encoding="utf-8")
            _git(repo, "add", ".sops.yaml")
            _git(repo, "commit", "-m", "touch sops")

            det_proc = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(det_proc.returncode, 0, det_proc.stdout + det_proc.stderr)
            self.assertIn("[review-diff] INFO constitution-guard:", det_proc.stdout)
            self.assertIn(".sops.yaml (Tier A: custody-path)", det_proc.stdout)

            rem = Path(tmp) / "no-rem.json"
            proc, _ = self._run_with_mock_server(
                repo,
                pass_mock,
                extra_args=("--format", "json", "--emit-remediation", str(rem)),
            )
            self.assertEqual(proc.returncode, 2)
            self.assertFalse(rem.exists())
            data = json.loads(proc.stdout)
            self.assertEqual(data["verdict"], "NEEDS-HUMAN")
            self.assertTrue(data["needs_human"])
            self.assertEqual(
                data["protected_paths"],
                [{"path": ".sops.yaml", "tier": "A", "classification": "custody-path"}],
            )

        # 1b. Tier B flake-dependency (flake.nix) -> informational PASS (exit 0)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "flake.nix").write_text("{ outputs = _: {}; }\n", encoding="utf-8")
            _git(repo, "add", "flake.nix")
            _git(repo, "commit", "-m", "touch flake")

            proc, _ = self._run_with_mock_server(repo, pass_mock, extra_args=("--format", "json"))
            self.assertEqual(proc.returncode, 0)
            data = json.loads(proc.stdout)
            self.assertEqual(data["verdict"], "PASS")
            self.assertFalse(data["needs_human"])
            self.assertEqual(
                data["protected_paths"],
                [{"path": "flake.nix", "tier": "B", "classification": "flake-dependency"}],
            )

        # 2. Tier B ARCHITECTURE.md +-only append -> constitution-amendment (informational PASS)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            with (repo / "ARCHITECTURE.md").open("a", encoding="utf-8") as fh:
                fh.write("Additional note.\n")
            _git(repo, "add", "ARCHITECTURE.md")
            _git(repo, "commit", "-m", "append constitution note")

            proc, _ = self._run_with_mock_server(repo, pass_mock, extra_args=("--format", "json"))
            self.assertEqual(proc.returncode, 0)
            data = json.loads(proc.stdout)
            self.assertEqual(data["verdict"], "PASS")
            self.assertFalse(data["needs_human"])
            self.assertEqual(
                data["protected_paths"],
                [{"path": "ARCHITECTURE.md", "tier": "B", "classification": "constitution-amendment"}],
            )

        # 2b. Tier B docs/DECISIONS.md +-only append -> constitution-amendment (informational PASS)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            with (repo / "docs" / "DECISIONS.md").open("a", encoding="utf-8") as fh:
                fh.write("| **D-03** | Three |\n")
            _git(repo, "add", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "append ADR")

            proc, _ = self._run_with_mock_server(repo, pass_mock, extra_args=("--format", "json"))
            self.assertEqual(proc.returncode, 0)
            data = json.loads(proc.stdout)
            self.assertEqual(data["verdict"], "PASS")
            self.assertFalse(data["needs_human"])
            self.assertEqual(
                data["protected_paths"],
                [{"path": "docs/DECISIONS.md", "tier": "B", "classification": "constitution-amendment"}],
            )

        # 3. Tier B ARCHITECTURE.md - line edit -> constitution-mutation
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "ARCHITECTURE.md").write_text(
                "# ARCH\n\nMutated living constitution.\n",
                encoding="utf-8",
            )
            _git(repo, "add", "ARCHITECTURE.md")
            _git(repo, "commit", "-m", "mutate constitution")

            proc, _ = self._run_with_mock_server(repo, pass_mock, extra_args=("--format", "json"))
            self.assertEqual(proc.returncode, 2)
            data = json.loads(proc.stdout)
            self.assertEqual(data["verdict"], "NEEDS-HUMAN")
            self.assertEqual(
                data["protected_paths"],
                [{"path": "ARCHITECTURE.md", "tier": "B", "classification": "constitution-mutation"}],
            )

        # 3b. Tier B docs/DECISIONS.md - line edit -> constitution-mutation
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "docs" / "DECISIONS.md").write_text(
                "# DECISIONS\n\n| ID | Decision |\n| :--- | :--- |\n| **D-01** | Mutated |\n| **D-02** | Two |\n",
                encoding="utf-8",
            )
            _git(repo, "add", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "mutate ADR")

            proc, _ = self._run_with_mock_server(repo, pass_mock, extra_args=("--format", "json"))
            self.assertEqual(proc.returncode, 2)
            data = json.loads(proc.stdout)
            self.assertEqual(data["verdict"], "NEEDS-HUMAN")
            self.assertEqual(
                data["protected_paths"],
                [{"path": "docs/DECISIONS.md", "tier": "B", "classification": "constitution-mutation"}],
            )

        # 4. Tier B scripts/nix-invariants.nix +-only -> invariant-addition, - line -> invariant-weakening
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            _git(repo, "checkout", "main")
            (repo / "scripts" / "nix-invariants.nix").write_text("cfg: { ok = true; }\n", encoding="utf-8")
            _git(repo, "add", "scripts/nix-invariants.nix")
            _git(repo, "commit", "-m", "add nix invariants")

            _git(repo, "checkout", "-B", "feat/test")
            with (repo / "scripts" / "nix-invariants.nix").open("a", encoding="utf-8") as fh:
                fh.write("# extra invariant\n")
            _git(repo, "add", "scripts/nix-invariants.nix")
            _git(repo, "commit", "-m", "add invariant comment")

            proc_add, _ = self._run_with_mock_server(repo, pass_mock, extra_args=("--format", "json"))
            self.assertEqual(proc_add.returncode, 0)
            data_add = json.loads(proc_add.stdout)
            self.assertEqual(data_add["verdict"], "PASS")
            self.assertFalse(data_add["needs_human"])
            self.assertEqual(
                data_add["protected_paths"],
                [
                    {
                        "path": "scripts/nix-invariants.nix",
                        "tier": "B",
                        "classification": "invariant-addition",
                    }
                ],
            )

            (repo / "scripts" / "nix-invariants.nix").write_text("cfg: { ok = false; }\n", encoding="utf-8")
            _git(repo, "add", "scripts/nix-invariants.nix")
            _git(repo, "commit", "-m", "weaken invariant")

            proc, _ = self._run_with_mock_server(repo, pass_mock, extra_args=("--format", "json"))
            self.assertEqual(proc.returncode, 2)
            data = json.loads(proc.stdout)
            self.assertEqual(data["verdict"], "NEEDS-HUMAN")
            self.assertEqual(
                data["protected_paths"],
                [
                    {
                        "path": "scripts/nix-invariants.nix",
                        "tier": "B",
                        "classification": "invariant-weakening",
                    }
                ],
            )

    def test_violation_precedence_over_needs_human(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            _git(repo, "checkout", "main")
            _write_split_constitution(
                repo,
                [("D-01", "Remote builds", "RAM", "Native builds", "check.sh")],
            )
            _git(repo, "add", "ARCHITECTURE.md", "docs/DECISIONS.md")
            _git(repo, "commit", "-m", "split constitution")

            _git(repo, "checkout", "-B", "feat/test")
            (repo / ".sops.yaml").write_text("creation_rules: []\n", encoding="utf-8")
            _git(repo, "add", ".sops.yaml")
            _git(repo, "commit", "-m", "touch custody file with violation")

            mock_json = json.dumps(
                {
                    "verdict": "VIOLATION",
                    "summary": "Touches custody file and violates D-01.",
                    "findings": [
                        {
                            "file": ".sops.yaml",
                            "line": 1,
                            "severity": "error",
                            "adr_id": "D-01",
                            "confidence": "high",
                            "message": "Violates D-01",
                            "remediation": "Revert custody violation",
                        }
                    ],
                }
            )
            rem = Path(tmp) / "rem-precedence.json"
            proc, _ = self._run_with_mock_server(
                repo,
                mock_json,
                extra_args=("--format", "json", "--emit-remediation", str(rem)),
            )
            self.assertEqual(proc.returncode, 1)
            self.assertTrue(rem.exists())
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["verdict"], "VIOLATION")
            self.assertTrue(payload["needs_human"])
            self.assertEqual(
                payload["protected_paths"],
                [{"path": ".sops.yaml", "tier": "A", "classification": "custody-path"}],
            )

    def test_ci_semantic_review_handles_three_verdicts_and_blocking_violation(self) -> None:
        ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertNotIn("continue-on-error: true", ci_yml)
        self.assertIn('if [ "$rc" -eq 2 ]; then', ci_yml)
        self.assertNotIn("CHANGES_" + "REQUESTED", ci_yml)
        self.assertIn('TRUSTED_DIR="$(mktemp -d)"', ci_yml)
        self.assertIn(
            'git show "origin/${{ github.base_ref }}:scripts/review-diff.sh" > "$TRUSTED_DIR/review-diff.sh"',
            ci_yml,
        )
        self.assertIn(
            'if git cat-file -e "origin/${{ github.base_ref }}:scripts/review_diff.py" 2>/dev/null; then',
            ci_yml,
        )
        self.assertIn(
            'git show "origin/${{ github.base_ref }}:scripts/review_diff.py" > "$TRUSTED_DIR/review_diff.py"',
            ci_yml,
        )
        for required in (
            "## Semantic review: VIOLATION",
            "## Semantic review: NEEDS-HUMAN",
            "## Semantic review: PASS",
            "Needs human review",
            "| File | Line | Severity | ADR | Finding | Fix |",
            '"$verdict" = "VIOLATION"',
            '"$verdict" = "NEEDS-HUMAN"',
            '"$verdict" = "PASS"',
        ):
            self.assertIn(required, ci_yml)

    def test_review_prompt_checklist_follows_adr_d48_and_narrow_adr_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "README.md").write_text("Minor doc tweak\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "doc tweak")

            proc = self._run_review(
                "--repo", str(repo), "--base", "main", "--head", "HEAD", "--print-review-prompt"
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            prompt = proc.stdout
            self.assertIn("ADR D-48", prompt)
            self.assertIn("tests/test_structural_invariants.py", prompt)
            self.assertIn("docs/DECISIONS.md", prompt)
            self.assertIn("bug-fix/tuning", prompt)
            self.assertIn("Minor doc, comment, or CI-hygiene fixes", prompt)
            self.assertNotIn("a check.sh ratchet", prompt)

    def test_review_prompt_checklist_matches_adr_numbering_ledger_path(self) -> None:
        # Case 1: split layout -> both checklist #4 and _check_adr_numbering use docs/DECISIONS.md
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "README.md").write_text("Split layout tweak\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "split tweak")

            prompt_proc = self._run_review(
                "--repo", str(repo), "--base", "main", "--head", "HEAD", "--print-review-prompt"
            )
            self.assertEqual(prompt_proc.returncode, 0, prompt_proc.stderr)
            checklist_4 = [
                line for line in prompt_proc.stdout.splitlines() if line.startswith("4. ADR parity:")
            ]
            self.assertEqual(len(checklist_4), 1)
            self.assertIn("in docs/DECISIONS.md", checklist_4[0])
            self.assertNotIn("in ARCHITECTURE.md", checklist_4[0])

            check_proc = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(check_proc.returncode, 0, check_proc.stdout + check_proc.stderr)
            self.assertIn("rows in docs/DECISIONS.md", check_proc.stdout)

        # Case 2: legacy pre-split layout -> both fall back to ARCHITECTURE.md
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            _git(repo, "checkout", "main")
            _git(repo, "rm", "-f", "docs/DECISIONS.md")
            (repo / "ARCHITECTURE.md").write_text(
                "# ARCH\n\n| ID | Decision |\n| :--- | :--- |\n| **D-01** | One |\n",
                encoding="utf-8",
            )
            _git(repo, "add", "ARCHITECTURE.md")
            _git(repo, "commit", "-m", "legacy single-file layout")
            _git(repo, "checkout", "-b", "feat/legacy-check")
            (repo / "README.md").write_text("Legacy layout tweak\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "legacy tweak")

            prompt_proc = self._run_review(
                "--repo", str(repo), "--base", "main", "--head", "HEAD", "--print-review-prompt"
            )
            self.assertEqual(prompt_proc.returncode, 0, prompt_proc.stderr)
            checklist_4 = [
                line for line in prompt_proc.stdout.splitlines() if line.startswith("4. ADR parity:")
            ]
            self.assertEqual(len(checklist_4), 1)
            self.assertIn("in ARCHITECTURE.md", checklist_4[0])
            self.assertNotIn("in docs/DECISIONS.md", checklist_4[0])

            check_proc = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(check_proc.returncode, 0, check_proc.stdout + check_proc.stderr)
            self.assertIn("rows in ARCHITECTURE.md", check_proc.stdout)


    def test_review_prompt_includes_head_file_context_and_skips_lockfiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            _git(repo, "checkout", "main")
            helper_file = repo / "tests" / "helpers.py"
            helper_file.parent.mkdir(parents=True, exist_ok=True)
            helper_file.write_text(
                "def assert_parity_helper() -> bool:\n"
                "    return True\n\n"
                + "\n".join(f"# spacer {i}" for i in range(20))
                + "\ndef run_check() -> bool:\n"
                "    return False\n",
                encoding="utf-8",
            )
            _git(repo, "add", "tests/helpers.py")
            _git(repo, "commit", "-m", "add helpers")

            _git(repo, "checkout", "-B", "feat/test")
            helper_file.write_text(
                helper_file.read_text(encoding="utf-8").replace(
                    "return False", "return assert_parity_helper()"
                ),
                encoding="utf-8",
            )
            (repo / "flake.lock").write_text('{"nodes": {"root": {}}}\n', encoding="utf-8")
            with (repo / "docs" / "DECISIONS.md").open("a", encoding="utf-8") as fh:
                fh.write("| **D-03** | Three |\n")
            (repo / "README.md").write_text("Doc note\n", encoding="utf-8")
            _git(repo, "add", "tests/helpers.py", "flake.lock", "docs/DECISIONS.md", "README.md")
            _git(repo, "commit", "-m", "use helper and touch flake.lock + DECISIONS.md")

            proc = self._run_review(
                "--repo", str(repo), "--base", "main", "--head", "HEAD", "--print-review-prompt"
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            prompt = proc.stdout
            self.assertIn("## Touched File Context (HEAD)", prompt)
            self.assertIn("### tests/helpers.py", prompt)
            self.assertIn("def assert_parity_helper() -> bool:", prompt)
            self.assertNotIn("### flake.lock", prompt)
            self.assertNotIn("### docs/DECISIONS.md", prompt)
            self.assertLess(prompt.index("### tests/helpers.py"), prompt.index("### README.md"))

    def test_review_diff_py_custody_and_extended_constitution_files(self) -> None:
        pass_mock = json.dumps({"verdict": "PASS", "summary": "Looks clean.", "findings": []})

        # Tier A custody-path: scripts/review_diff.py -> NEEDS-HUMAN (exit 2)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "scripts" / "review_diff.py").write_text("# gatekeeper\n", encoding="utf-8")
            _git(repo, "add", "scripts/review_diff.py")
            _git(repo, "commit", "-m", "touch review_diff.py")

            proc, _ = self._run_with_mock_server(repo, pass_mock, extra_args=("--format", "json"))
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["verdict"], "NEEDS-HUMAN")
            self.assertEqual(
                data["protected_paths"],
                [{"path": "scripts/review_diff.py", "tier": "A", "classification": "custody-path"}],
            )

        # Extended CONSTITUTION_FILES: additive -> PASS (exit 0), removal -> NEEDS-HUMAN (exit 2)
        cases = [
            ("AGENTS.md", "constitution-amendment", "constitution-mutation"),
            ("docs/app-flake-contract.md", "constitution-amendment", "constitution-mutation"),
            ("tests/test_dr_and_build_verification.py", "invariant-addition", "invariant-weakening"),
        ]
        for rel, add_cls, del_cls in cases:
            with self.subTest(rel=rel), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                _init_temp_repo(repo)
                _git(repo, "checkout", "main")
                target = repo / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("line1\nline2\n", encoding="utf-8")
                _git(repo, "add", rel)
                _git(repo, "commit", "-m", f"seed {rel}")

                _git(repo, "checkout", "-B", "feat/test")
                with target.open("a", encoding="utf-8") as fh:
                    fh.write("line3\n")
                _git(repo, "add", rel)
                _git(repo, "commit", "-m", f"append {rel}")

                proc_add, _ = self._run_with_mock_server(
                    repo, pass_mock, extra_args=("--format", "json")
                )
                self.assertEqual(proc_add.returncode, 0, proc_add.stdout + proc_add.stderr)
                data_add = json.loads(proc_add.stdout)
                self.assertEqual(data_add["verdict"], "PASS")
                self.assertEqual(
                    data_add["protected_paths"],
                    [{"path": rel, "tier": "B", "classification": add_cls}],
                )

                target.write_text("line1\n", encoding="utf-8")
                _git(repo, "add", rel)
                _git(repo, "commit", "-m", f"remove from {rel}")

                proc_del, _ = self._run_with_mock_server(
                    repo, pass_mock, extra_args=("--format", "json")
                )
                self.assertEqual(proc_del.returncode, 2, proc_del.stdout + proc_del.stderr)
                data_del = json.loads(proc_del.stdout)
                self.assertEqual(data_del["verdict"], "NEEDS-HUMAN")
                self.assertEqual(
                    data_del["protected_paths"],
                    [{"path": rel, "tier": "B", "classification": del_cls}],
                )


class SemanticReviewEscalationTests(_SequenceServerMixin, unittest.TestCase):
    """Verify second-pass escalation on NEEDS-HUMAN and medium-confidence VIOLATION (ADR D-57)."""

    def test_semantic_escalates_on_needs_human_and_resolves_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "README.md").write_text("Escalation test\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs")

            uncertain = json.dumps(
                {
                    "verdict": "NEEDS-HUMAN",
                    "summary": "Unsure about helper outside hunk.",
                    "findings": [
                        {
                            "file": "README.md",
                            "line": 1,
                            "severity": "warning",
                            "confidence": "medium",
                            "message": "Uncertain context",
                        }
                    ],
                }
            )
            resolved = json.dumps({"verdict": "PASS", "summary": "Verified clean.", "findings": []})
            proc, models = self._run_with_sequence_server(
                repo,
                [
                    (200, {"choices": [{"message": {"content": uncertain}}]}),
                    (200, {"choices": [{"message": {"content": resolved}}]}),
                ],
                extra_args=(
                    "--model",
                    "anthropic/claude-haiku-5.5",
                    "--escalation-model",
                    "anthropic/claude-sonnet-5.5",
                ),
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(
                models,
                ["anthropic/claude-haiku-5.5", "anthropic/claude-sonnet-5.5"],
            )
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["verdict"], "PASS")
            self.assertEqual(payload["model_used"], "anthropic/claude-sonnet-5.5")
            self.assertEqual(payload["escalated_from"], "anthropic/claude-haiku-5.5")

    def test_semantic_escalates_on_medium_violation_but_not_high_violation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "README.md").write_text("Medium vs high violation\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "docs")

            med_violation = json.dumps(
                {
                    "verdict": "VIOLATION",
                    "summary": "Maybe broken.",
                    "findings": [
                        {
                            "file": "README.md",
                            "line": 1,
                            "severity": "error",
                            "confidence": "medium",
                            "message": "Possible issue",
                            "remediation": "Check it",
                        }
                    ],
                }
            )
            resolved_pass = json.dumps({"verdict": "PASS", "summary": "False alarm.", "findings": []})
            proc_med, models_med = self._run_with_sequence_server(
                repo,
                [
                    (200, {"choices": [{"message": {"content": med_violation}}]}),
                    (200, {"choices": [{"message": {"content": resolved_pass}}]}),
                ],
                extra_args=(
                    "--model",
                    "anthropic/claude-haiku-5.5",
                    "--escalation-model",
                    "anthropic/claude-sonnet-5.5",
                ),
            )
            self.assertEqual(proc_med.returncode, 0, proc_med.stdout + proc_med.stderr)
            self.assertEqual(
                models_med,
                ["anthropic/claude-haiku-5.5", "anthropic/claude-sonnet-5.5"],
            )

            high_violation = json.dumps(
                {
                    "verdict": "VIOLATION",
                    "summary": "Definite bug.",
                    "findings": [
                        {
                            "file": "README.md",
                            "line": 1,
                            "severity": "error",
                            "confidence": "high",
                            "message": "Concrete bug",
                            "remediation": "Fix it",
                        }
                    ],
                }
            )
            proc_high, models_high = self._run_with_sequence_server(
                repo,
                [
                    (200, {"choices": [{"message": {"content": high_violation}}]}),
                ],
                extra_args=(
                    "--model",
                    "anthropic/claude-haiku-5.5",
                    "--escalation-model",
                    "anthropic/claude-sonnet-5.5",
                ),
            )
            self.assertEqual(proc_high.returncode, 1)
            self.assertEqual(models_high, ["anthropic/claude-haiku-5.5"])


if __name__ == "__main__":
    unittest.main()
