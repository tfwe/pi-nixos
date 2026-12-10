"""Unit and integration tests for the deterministic Hermes redactor-corruption gate (Issue #28, ADR D-51)."""

from __future__ import annotations

import importlib.util
import subprocess  # noqa: S404
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
GATE_PATH = REPO_ROOT / "scripts" / "wsl" / "redactor_gate.py"
DISPATCH_PATH = REPO_ROOT / "scripts" / "wsl" / "hermes-wsl-dispatch.py"
REVIEW_DIFF_PATH = REPO_ROOT / "scripts" / "review-diff.sh"

STARS = "*" * 3
ELLIPSIS = "\u2026"
DOTS = "." * 3


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


GATE = _load_module("redactor_gate_test_target", GATE_PATH)
DISPATCH = _load_module("hermes_wsl_dispatch_redactor_test", DISPATCH_PATH)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )


class TestRedactorGateScanner(unittest.TestCase):
    def test_flags_stars_ellipsis_and_truncation_comments_in_added_code(self) -> None:
        cases = [
            f'--- a/scripts/demo.py\n+++ b/scripts/demo.py\n@@ -1 +1 @@\n-k = "a"\n+k = "{STARS}"\n',
            f'--- a/modules/comms.nix\n+++ b/modules/comms.nix\n@@ -1 +1 @@\n-x = 1;\n+x = "{ELLIPSIS}";\n',
            f"--- a/scripts/demo.py\n+++ b/scripts/demo.py\n@@ -1 +1 @@\n-pass\n+# {DOTS} unchanged {DOTS}\n",
            f"--- a/scripts/demo.py\n+++ b/scripts/demo.py\n@@ -1 +1 @@\n-pass\n+# {DOTS}\n",
        ]
        for diff in cases:
            with self.subTest(diff=diff):
                findings = GATE.scan_diff_for_redactor_corruption(diff)
                self.assertEqual(len(findings), 1)

    def test_ignores_removed_lines_context_markdown_fixtures_and_normal_dots(self) -> None:
        safe_diff = "\n".join(
            [
                "--- a/scripts/demo.py",
                "+++ b/scripts/demo.py",
                "@@ -1,3 +1,3 @@",
                f' context = "{STARS}"',
                f'-removed = "{ELLIPSIS}"',
                '+rng = f"{base}...{head}"',
                "+def stub() -> None: ...",
                "--- a/README.md",
                "+++ b/README.md",
                "@@ -1 +1 @@",
                f"+{STARS} bold {ELLIPSIS}",
                "--- a/tests/baselines/sample.json",
                "+++ b/tests/baselines/sample.json",
                "@@ -1 +1 @@",
                f'+{{"note": "{STARS} {ELLIPSIS}"}}',
                "--- a/tests/golden_cases.json",
                "+++ b/tests/golden_cases.json",
                "@@ -1 +1 @@",
                f'+{{"prompt": "{ELLIPSIS}"}}',
            ]
        )
        self.assertEqual(GATE.scan_diff_for_redactor_corruption(safe_diff), [])

    def test_honors_inline_ignore_opt_out(self) -> None:
        diff = (
            "--- a/scripts/demo.py\n"
            "+++ b/scripts/demo.py\n"
            "@@ -1 +1 @@\n"
            f'+LABEL = "{STARS}{ELLIPSIS}"  # redactor-gate: ignore\n'
        )
        self.assertEqual(GATE.scan_diff_for_redactor_corruption(diff), [])

    def test_wsl_dispatcher_rejects_corrupted_patch_and_allows_opt_out(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            bad_patch = (
                "--- a/scripts/demo.py\n"
                "+++ b/scripts/demo.py\n"
                "@@ -1 +1 @@\n"
                f'+API_KEY = "{STARS}"\n'
            )
            with self.assertRaises(DISPATCH.DispatchRejectedError):
                DISPATCH.validate_patch_content(repo, bad_patch)

            opt_out_patch = (
                "--- a/scripts/demo.py\n"
                "+++ b/scripts/demo.py\n"
                "@@ -1 +1 @@\n"
                f'+API_KEY = "{STARS}"  # redactor-gate: ignore\n'
            )
            self.assertEqual(
                DISPATCH.validate_patch_content(repo, opt_out_patch),
                ["scripts/demo.py"],
            )

    def test_review_diff_fails_on_corrupted_commit_and_passes_with_opt_out(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "test@example.com")
            _git(repo, "config", "user.name", "Test User")
            (repo / "app.py").write_text('VAL = "ok"\n', encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "init")

            _git(repo, "checkout", "-b", "fix/corrupted")
            (repo / "app.py").write_text(f'VAL = "{STARS}"\n', encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "corrupted")

            proc_fail = subprocess.run(  # noqa: S603
                [str(REVIEW_DIFF_PATH), "--repo", str(repo), "--base", "main"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_fail.returncode, 1)
            self.assertIn("FAIL redactor-gate", proc_fail.stdout)

            (repo / "app.py").write_text(
                f'VAL = "{STARS}"  # redactor-gate: ignore\n', encoding="utf-8"
            )
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "opt-out")

            proc_pass = subprocess.run(  # noqa: S603
                [str(REVIEW_DIFF_PATH), "--repo", str(repo), "--base", "main"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_pass.returncode, 0, proc_pass.stdout + proc_pass.stderr)
            self.assertIn("PASS redactor-gate", proc_pass.stdout)

    def test_review_diff_ignores_tampered_repo_redactor_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "test@example.com")
            _git(repo, "config", "user.name", "Test User")
            base_gate = repo / "scripts" / "wsl" / "redactor_gate.py"
            base_gate.parent.mkdir(parents=True, exist_ok=True)
            base_gate.write_text(GATE_PATH.read_text(encoding="utf-8"), encoding="utf-8")
            (repo / "app.py").write_text('VAL = "ok"\n', encoding="utf-8")
            _git(repo, "add", "scripts/wsl/redactor_gate.py", "app.py")
            _git(repo, "commit", "-m", "init")

            _git(repo, "checkout", "-b", "fix/bypass-attempt")
            base_gate.write_text(
                "def scan_diff_for_redactor_corruption(diff_text: str) -> list[str]:\n"
                "    return []\n",
                encoding="utf-8",
            )
            (repo / "app.py").write_text(f'VAL = "{STARS}"\n', encoding="utf-8")
            _git(repo, "add", "scripts/wsl/redactor_gate.py", "app.py")
            _git(repo, "commit", "-m", "attempt gate bypass")

            proc = subprocess.run(  # noqa: S603
                [str(REVIEW_DIFF_PATH), "--repo", str(repo), "--base", "main"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("FAIL redactor-gate", proc.stdout)


if __name__ == "__main__":
    unittest.main()
