"""Unit and smoke tests for scripts/review-diff.sh (stdlib unittest, pytest-compatible)."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
REVIEW_SCRIPT = REPO_ROOT / "scripts" / "review-diff.sh"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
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
    def _run_review(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(REVIEW_SCRIPT), *args],
            capture_output=True,
            text=True,
            check=False,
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

    def test_smoke_on_live_repo_head(self) -> None:
        proc = self._run_review("--repo", str(REPO_ROOT), "--base", "HEAD", "--head", "HEAD")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("ALL CHECKS PASSED", proc.stdout)


if __name__ == "__main__":
    unittest.main()
