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

    def test_semantic_format_json_emits_structured_findings(self) -> None:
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
            self.assertEqual(payload["verdict"], "CHANGES_REQUESTED")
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
            self.assertEqual(json.loads(proc_legacy.stdout)["verdict"], "CHANGES_REQUESTED")

    def test_semantic_emit_remediation_on_changes_requested_and_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            (repo / "modules" / "demo.nix").write_text("{ }: {}\n", encoding="utf-8")
            _git(repo, "add", "modules/demo.nix")
            _git(repo, "commit", "-m", "add demo")
            remediation_path = Path(tmp) / "remediation.json"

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
            self.assertEqual(payload["verdict"], "CHANGES_REQUESTED")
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
                    "verdict": "CHANGES_REQUESTED",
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
        script = (REPO_ROOT / "scripts" / "review-diff.sh").read_text(encoding="utf-8")
        self.assertIn('DEFAULT_MODEL = "google/gemma-4-31b-it:free"', script)
        self.assertNotIn('DEFAULT_MODEL = "openai/gpt-oss-20b"', script)
        self.assertIn("Unified diff polarity rules:", script)
        self.assertIn("REMOVED by this PR", script)

    def test_ci_semantic_review_is_advisory(self) -> None:
        ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("continue-on-error: true", ci_yml)



class SemanticReviewFallbackTests(unittest.TestCase):
    """Verify transient 429/5xx model fallback and non-retryable 401 fail-fast."""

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

    def test_default_fallback_models_use_haiku_floor(self) -> None:
        script = (REPO_ROOT / "scripts" / "review-diff.sh").read_text(encoding="utf-8")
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

if __name__ == "__main__":
    unittest.main()
