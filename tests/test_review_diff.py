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
        "# ARCH\n\n| ID | Decision |\n| :--- | :--- |\n| **D-01** | One |\n| **D-02** | Two |\n",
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
            (repo / "ARCHITECTURE.md").write_text(
                "# ARCH\n\n| **D-01** | One |\n| **D-03** | Three |\n",
                encoding="utf-8",
            )
            _git(repo, "add", "ARCHITECTURE.md")
            _git(repo, "commit", "-m", "bad adr gap")

            proc = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc.returncode, 1)
            self.assertIn("FAIL adr-numbering", proc.stdout)

            (repo / "ARCHITECTURE.md").write_text(
                "# ARCH\n\n| **D-01** | One |\n| **D-01** | Dup |\n",
                encoding="utf-8",
            )
            _git(repo, "add", "ARCHITECTURE.md")
            _git(repo, "commit", "-m", "bad adr dup")
            proc2 = self._run_review("--repo", str(repo), "--base", "main", "--head", "HEAD")
            self.assertEqual(proc2.returncode, 1)
            self.assertIn("FAIL adr-numbering", proc2.stdout)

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

    def test_semantic_changes_requested_emits_file_line_findings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "modules" / "demo.nix").write_text("{ }: {}\n", encoding="utf-8")
            _git(repo, "add", "modules/demo.nix")
            _git(repo, "commit", "-m", "add demo")

            mock_json = json.dumps(
                {
                    "verdict": "CHANGES_REQUESTED",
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
            self.assertIn("semantic CHANGES_REQUESTED: Missing check.sh ratchet.", proc.stdout)
            self.assertIn("modules/demo.nix:1: [error] New module lacks check.sh assertion", proc.stdout)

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
        proc = self._run_review("--repo", str(REPO_ROOT), "--base", "HEAD", "--head", "HEAD")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("ALL CHECKS PASSED", proc.stdout)


if __name__ == "__main__":
    unittest.main()
