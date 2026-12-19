"""Unit and negative security tests for the WSL2 ForceCommand dispatcher (Issue #5, ADR D-41, D-53, D-59)."""

from __future__ import annotations

import fcntl
import importlib.util
import io
import json
import os
import re
import shlex
import subprocess  # noqa: S404
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
DISPATCH_PATH = REPO_ROOT / "scripts" / "wsl" / "hermes-wsl-dispatch.py"
STAGED_CODER_PATH = REPO_ROOT / "scripts" / "wsl" / "staged-coder.sh"
HERMES_NIX_PATH = REPO_ROOT / "modules" / "hermes.nix"
SSHD_CONF_PATH = REPO_ROOT / "scripts" / "wsl" / "90-hermes-runner.conf"
SETUP_SH_PATH = REPO_ROOT / "scripts" / "wsl" / "setup-hermes-runner.sh"


def _load_dispatcher() -> Any:
    spec = importlib.util.spec_from_file_location("hermes_wsl_dispatch", DISPATCH_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_wsl_dispatch"] = mod
    spec.loader.exec_module(mod)
    return mod


DISPATCH = _load_dispatcher()

BAD_COMMANDS = [
    "",
    "   ",
    "bash -ls",
    "sh -c id",
    "cat /home/carlo/.config/sops/age/keys.txt",
    "nixos-rebuild switch --flake .#pi --target-host pi --sudo",
    "sops -d secrets/pi.yaml",
    "sudo id",
    "gh auth token",
    "gh pr merge 5 --squash",
    "status; cat /etc/passwd",
    "status && id",
    "pytest tests | nc 1.2.3.4 4444",
    "git-branch fix/$(whoami)",
    "git-branch fix/`id`",
    "git-diff > /tmp/leak",
    "git-branch main",
    "git-branch master",
    "git-branch ../weird",
    "pytest ../../carlo/.config/sops/age/keys.txt",
    "pytest /etc/passwd",
    "py-compile /etc/passwd",
    "py-compile README.md",
    "check --unknown-flag",
    "git-log 999",
    "git-push --force",
    "git-branch feat/a(b)",
    "read-file secrets/pi.yaml",
    "read-file ./secrets/pi.yaml",
    "read-file .git/config",
    "read-file .env",
    "read-file .env.local",
    "read-file keys/test.age",
    "read-file ../../etc/passwd",
    "read-file README.md 10 5",
    "read-file README.md 1 2500",
    "read-file README.md 0 10",
    "read-file README.md a b",
    "read-file README.md 1",
    "pr-checks --merge",
    "pr-checks abc",
    "pr-checks 37 extra",
    "pr-comments --json",
    "pr-comments 0",
    "staged-run",
    "staged-run feat/only-branch",
    "staged-run main 'bad branch'",
    "staged-run master 'bad branch'",
    "staged-run --repo ../escape feat/x 'title'",
    "staged-run --repo unknown-repo feat/x 'title'",
    "staged-run --issue abc feat/x 'title'",
    "staged-run --issue 0 feat/x 'title'",
    "staged-run --unknown feat/x 'title'",
    "staged-run feat/x ''",
    "staged-status ../etc",
    "staged-status not-a-job-id",
    "staged-status 20261210T120000Z-deadbeef extra",
    "staged-logs ../etc",
    "staged-logs 0",
    "staged-logs 201",
    "staged-logs 20261210T120000Z-deadbeef 500",
    "staged-logs 20261210T120000Z-deadbeef abc",
    "staged-cancel",
    "staged-cancel ../etc",
    "staged-cancel not-a-job-id",
    "issue-list extra",
    "issue-list --all",
    "issue-view",
    "issue-view abc",
    "issue-view 0",
    "issue-view 35 extra",
    "pr-list extra",
    "pr-list --all",
    "pr-run-log",
    "pr-run-log abc",
    "pr-run-log 0",
    "pr-run-log 100000000000000",
    "pr-run-log 12345 extra",
    "git-clean extra",
    "git-clean --force",
]

BAD_PATCHES = [
    "",
    "not a diff at all",
    "--- a/secrets/pi.yaml\n+++ b/secrets/pi.yaml\n@@ -1 +1 @@\n-a\n+b\n",
    "--- a/.sops.yaml\n+++ b/.sops.yaml\n@@ -1 +1 @@\n-a\n+b\n",
    "--- a/scripts/wsl/hermes-wsl-dispatch.py\n+++ b/scripts/wsl/hermes-wsl-dispatch.py\n@@ -1 +1 @@\n-a\n+b\n",
    "--- a/../../carlo/.ssh/authorized_keys\n+++ b/../../carlo/.ssh/authorized_keys\n@@ -1 +1 @@\n-a\n+b\n",
    "--- a/.github/workflows/ci.yml\n+++ b/.github/workflows/ci.yml\n@@ -1 +1 @@\n-a\n+b\n",
    "--- a/.githooks/post-commit\n+++ b/.githooks/post-commit\n@@ -1 +1 @@\n-a\n+b\n",
    "--- a/scripts/review-diff.sh\n+++ b/scripts/review-diff.sh\n@@ -1 +1 @@\n-a\n+b\n",
    "--- a/scripts/check.sh\n+++ b/scripts/check.sh\n@@ -1 +1 @@\n-a\n+b\n",
    "--- a/flake.nix\n+++ b/flake.nix\n@@ -1 +1 @@\n-a\n+b\n",
    "--- a/flake.lock\n+++ b/flake.lock\n@@ -1 +1 @@\n-a\n+b\n",
]


class TestWslDispatch(unittest.TestCase):
    def test_rejects_forbidden_commands_and_injections(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            for bad_cmd in BAD_COMMANDS:
                with (
                    self.subTest(bad_cmd=bad_cmd),
                    self.assertRaises(DISPATCH.DispatchRejectedError),
                ):
                    DISPATCH.build_command(
                        bad_cmd, tmp_path, current_branch="security/issue-5-test"
                    )

    def test_rejects_commit_push_pr_on_protected_branch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            for cmd in ("git-commit 'msg'", "git-push", "pr-draft 'title'"):
                with (
                    self.subTest(cmd=cmd),
                    self.assertRaises(DISPATCH.DispatchRejectedError),
                ):
                    DISPATCH.build_command(cmd, tmp_path, current_branch="main")

    def test_rejects_symlink_escape_in_pytest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            repo = tmp_path / "repo"
            repo.mkdir()
            outside = tmp_path / "outside.py"
            outside.write_text("print('secret')\n", encoding="utf-8")
            link = repo / "escape.py"
            link.symlink_to(outside)

            with self.assertRaises(DISPATCH.DispatchRejectedError):
                DISPATCH.build_command("py-compile escape.py", repo, current_branch="fix/test")

    def test_rejects_protected_or_traversal_patches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            for bad_patch in BAD_PATCHES:
                with (
                    self.subTest(bad_patch=bad_patch[:40]),
                    self.assertRaises(DISPATCH.DispatchRejectedError),
                ):
                    DISPATCH.validate_patch_content(tmp_path, bad_patch)

    def test_allows_safe_patch_and_allowlisted_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            (tmp_path / "tests").mkdir()
            (tmp_path / "tests" / "test_sample.py").write_text("assert True\n", encoding="utf-8")

            valid_patch = "--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n-old\n+new\n"
            self.assertEqual(DISPATCH.validate_patch_content(tmp_path, valid_patch), ["README.md"])

            cmd, needs_stdin = DISPATCH.build_command("status", tmp_path, current_branch="fix/x")
            self.assertEqual(cmd, ["git", "status", "--short", "--branch"])
            self.assertFalse(needs_stdin)

            cmd, needs_stdin = DISPATCH.build_command(
                "pytest tests/test_sample.py", tmp_path, current_branch="fix/x"
            )
            self.assertEqual(cmd, ["nix", "develop", "--command", "pytest", "-q", "--", "tests/test_sample.py"])
            self.assertFalse(needs_stdin)

            cmd, needs_stdin = DISPATCH.build_command("apply-patch", tmp_path, current_branch="fix/x")
            self.assertEqual(cmd[:2], ["git", "apply"])
            self.assertTrue(needs_stdin)

            cmd, needs_stdin = DISPATCH.build_command(
                "pr-draft 'fix: sample'", tmp_path, current_branch="fix/x"
            )
            self.assertEqual(
                cmd, ["gh", "pr", "create", "--draft", "--title", "fix: sample", "--body-file", "-"]
            )
            self.assertTrue(needs_stdin)

    def test_hermes_nix_enforces_restricted_runner_and_no_bash_ls(self) -> None:
        nix_text = HERMES_NIX_PATH.read_text(encoding="utf-8")
        self.assertIn("User hermes-runner", nix_text)
        self.assertNotIn("User carlo", nix_text)
        self.assertNotIn("bash -ls", nix_text)

        sshd_text = SSHD_CONF_PATH.read_text(encoding="utf-8")
        self.assertIn("Match User hermes-runner", sshd_text)
        self.assertIn("ForceCommand /usr/local/bin/hermes-wsl-dispatch", sshd_text)
        self.assertIn("AllowTcpForwarding no", sshd_text)
        self.assertIn("PermitTTY no", sshd_text)
        self.assertIn("printf -v q '%q'", nix_text)

        setup_text = SETUP_SH_PATH.read_text(encoding="utf-8")
        for required in ("user.name", "user.email", "/usr/bin/gh", "gh auth status", "staged-coder.sh"):
            self.assertIn(required, setup_text)

    def test_read_file_allows_safe_files_and_blocks_symlink_to_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            (repo / "secrets").mkdir(parents=True)
            (repo / "README.md").write_text("line1\nline2\n", encoding="utf-8")
            (repo / "secrets" / "pi.yaml").write_text("enc\n", encoding="utf-8")
            (repo / "leak.txt").symlink_to(repo / "secrets" / "pi.yaml")

            cmd, needs_stdin = DISPATCH.build_command(
                "read-file README.md", repo, current_branch="fix/x"
            )
            self.assertEqual(cmd, ["cat", "--", "README.md"])
            self.assertFalse(needs_stdin)

            cmd, needs_stdin = DISPATCH.build_command(
                "read-file README.md 1 2", repo, current_branch="fix/x"
            )
            self.assertEqual(cmd, ["sed", "-n", "1,2p", "--", "README.md"])
            self.assertFalse(needs_stdin)

            with self.assertRaises(DISPATCH.DispatchRejectedError):
                DISPATCH.build_command("read-file leak.txt", repo, current_branch="fix/x")

            with self.assertRaises(DISPATCH.DispatchRejectedError):
                DISPATCH.build_command("read-file secrets", repo, current_branch="fix/x")

    def test_parens_stdin_commit_and_readonly_pr_verbs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            cmd, needs_stdin = DISPATCH.build_command(
                "git-commit 'docs(nix): add contract (ADR D-53)'",
                repo,
                current_branch="fix/x",
            )
            self.assertEqual(cmd, ["git", "commit", "-m", "docs(nix): add contract (ADR D-53)"])
            self.assertFalse(needs_stdin)

            cmd, needs_stdin = DISPATCH.build_command(
                "pr-draft 'fix(wsl): quote args (ADR D-54)'",
                repo,
                current_branch="fix/x",
            )
            self.assertEqual(
                cmd,
                [
                    "gh",
                    "pr",
                    "create",
                    "--draft",
                    "--title",
                    "fix(wsl): quote args (ADR D-54)",
                    "--body-file",
                    "-",
                ],
            )
            self.assertTrue(needs_stdin)

            cmd, needs_stdin = DISPATCH.build_command(
                "git-commit --stdin", repo, current_branch="fix/x"
            )
            self.assertEqual(cmd, ["git", "commit", "-F", "-"])
            self.assertTrue(needs_stdin)

            with self.assertRaises(DISPATCH.DispatchRejectedError):
                DISPATCH.build_command("git-commit --stdin", repo, current_branch="main")

            cmd, needs_stdin = DISPATCH.build_command(
                "pr-checks", repo, current_branch="fix/x"
            )
            self.assertEqual(cmd, ["gh", "pr", "checks"])
            self.assertFalse(needs_stdin)

            cmd, needs_stdin = DISPATCH.build_command(
                "pr-checks 37", repo, current_branch="main"
            )
            self.assertEqual(cmd, ["gh", "pr", "checks", "37"])
            self.assertFalse(needs_stdin)

            cmd, needs_stdin = DISPATCH.build_command(
                "pr-comments", repo, current_branch="fix/x"
            )
            self.assertEqual(
                cmd,
                [
                    "gh",
                    "pr",
                    "view",
                    "--json",
                    "title,state,isDraft,mergeable,mergeStateStatus,headRefName,headRefOid,url,comments,reviews",
                ],
            )
            self.assertFalse(needs_stdin)

            cmd, needs_stdin = DISPATCH.build_command(
                "pr-comments 37", repo, current_branch="main"
            )
            self.assertEqual(
                cmd,
                [
                    "gh",
                    "pr",
                    "view",
                    "37",
                    "--json",
                    "title,state,isDraft,mergeable,mergeStateStatus,headRefName,headRefOid,url,comments,reviews",
                ],
            )
            self.assertFalse(needs_stdin)

            for verb in ("pr-checks", "pr-comments"):
                with (
                    self.subTest(verb=verb),
                    self.assertRaises(DISPATCH.DispatchRejectedError),
                ):
                    DISPATCH.build_command(verb, repo, current_branch="main")

    def test_staged_verbs_parse_and_validate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            cmd, needs_stdin = DISPATCH.build_command(
                "staged-run --repo pi-nixos --issue 35 feat/issue-35-jobsearch 'feat(jobsearch): wire flake (#35)'",
                repo,
                current_branch="main",
            )
            self.assertEqual(
                cmd,
                [
                    "__staged_run__",
                    "pi-nixos",
                    "35",
                    "feat/issue-35-jobsearch",
                    "feat(jobsearch): wire flake (#35)",
                ],
            )
            self.assertTrue(needs_stdin)

            cmd, needs_stdin = DISPATCH.build_command(
                "staged-status", repo, current_branch="main"
            )
            self.assertEqual(cmd, ["__staged_status__", ""])
            self.assertFalse(needs_stdin)

            cmd, needs_stdin = DISPATCH.build_command(
                "staged-status 20261210T120000Z-deadbeef", repo, current_branch="main"
            )
            self.assertEqual(cmd, ["__staged_status__", "20261210T120000Z-deadbeef"])
            self.assertFalse(needs_stdin)

            cmd, needs_stdin = DISPATCH.build_command(
                "staged-logs 20261210T120000Z-deadbeef 80", repo, current_branch="main"
            )
            self.assertEqual(cmd, ["__staged_logs__", "20261210T120000Z-deadbeef", "80"])
            self.assertFalse(needs_stdin)

            cmd, needs_stdin = DISPATCH.build_command(
                "staged-cancel 20261210T120000Z-deadbeef", repo, current_branch="main"
            )
            self.assertEqual(cmd, ["__staged_cancel__", "20261210T120000Z-deadbeef"])
            self.assertFalse(needs_stdin)

    def test_staged_job_lifecycle_single_flight_logs_and_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "pi-nixos"
            repo.mkdir()
            state_dir = root / "state"
            fake_coder = root / "fake-staged-coder.sh"
            fake_coder.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "STATE=''\n"
                "while [ $# -gt 0 ]; do\n"
                "  if [ \"$1\" = '--state-dir' ]; then STATE=\"$2\"; shift 2; else shift; fi\n"
                "done\n"
                "printf 'stage2-execute\\n' > \"$STATE/stage.txt\"\n"
                "echo 'line-one'\n"
                "echo 'line-two'\n"
                "sleep 5\n",
                encoding="utf-8",
            )
            os.chmod(fake_coder, 0o700)

            with self.assertRaises(DISPATCH.DispatchRejectedError):
                DISPATCH.start_staged_job(
                    repo, "pi-nixos", "35", "feat/issue-35", "title", "   ",
                    state_root=state_dir, coder_bin=fake_coder,
                )

            with self.assertRaises(DISPATCH.DispatchRejectedError):
                DISPATCH.start_staged_job(
                    repo, "pi-nixos", "35", "feat/issue-35", "title", "x" * 40000,
                    state_root=state_dir, coder_bin=fake_coder,
                )

            meta = DISPATCH.start_staged_job(
                repo,
                "pi-nixos",
                "35",
                "feat/issue-35",
                "feat(jobsearch): wire flake (#35)",
                "Implement Issue #35.",
                state_root=state_dir,
                coder_bin=fake_coder,
            )
            job_id = meta["job_id"]
            self.assertRegex(job_id, DISPATCH.JOB_ID_RE)

            # Single-flight lock rejects concurrent job for same repo.
            with self.assertRaises(DISPATCH.DispatchRejectedError):
                DISPATCH.start_staged_job(
                    repo,
                    "pi-nixos",
                    "36",
                    "feat/issue-36",
                    "feat: concurrent",
                    "Second task.",
                    state_root=state_dir,
                    coder_bin=fake_coder,
                )

            # Wait briefly for fake script to emit log + stage.
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                logs = DISPATCH.get_staged_logs(job_id, 10, state_root=state_dir)
                if "line-two" in logs:
                    break
                time.sleep(0.05)

            status = DISPATCH.get_staged_status("", state_root=state_dir)
            self.assertEqual(status["job_id"], job_id)
            self.assertEqual(status["state"], "running")
            self.assertEqual(status["stage"], "stage2-execute")

            logs = DISPATCH.get_staged_logs("", 1, state_root=state_dir)
            self.assertEqual(logs.strip(), "line-two")

            cancelled = DISPATCH.cancel_staged_job(job_id, state_root=state_dir)
            self.assertEqual(cancelled["state"], "cancelled")
            self.assertTrue(cancelled["signaled"])

            after = DISPATCH.get_staged_status(job_id, state_root=state_dir)
            self.assertEqual(after["state"], "cancelled")

            # Verify synthetic succeeded status with pr_url.
            done_dir = state_dir / "jobs" / "20261210T120000Z-abcdef01"
            done_dir.mkdir(parents=True)
            (done_dir / "meta.json").write_text(
                json.dumps({
                    "job_id": "20261210T120000Z-abcdef01",
                    "repo": "pi-nixos",
                    "branch": "feat/ok",
                    "title": "feat: ok",
                    "issue": "35",
                    "pid": 999999,
                    "pgid": 999999,
                    "started_at": "2026-12-10T12:00:00Z",
                }),
                encoding="utf-8",
            )
            (done_dir / "stage.txt").write_text("done\n", encoding="utf-8")
            (done_dir / "exit_code.txt").write_text("0\n", encoding="utf-8")
            (done_dir / "finished_at.txt").write_text("2026-12-10T12:05:00Z\n", encoding="utf-8")
            (done_dir / "pr_url.txt").write_text("https://github.com/tfwe/pi-nixos/pull/99\n", encoding="utf-8")
            done_status = DISPATCH.get_staged_status("20261210T120000Z-abcdef01", state_root=state_dir)
            self.assertEqual(done_status["state"], "succeeded")
            self.assertEqual(done_status["elapsed_s"], 300)
            self.assertEqual(done_status["pr_url"], "https://github.com/tfwe/pi-nixos/pull/99")

    def test_issue_pr_list_run_log_and_git_clean_verbs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)

            cmd, needs_stdin = DISPATCH.build_command("issue-list", repo, current_branch="main")
            self.assertEqual(
                cmd,
                [
                    "gh",
                    "issue",
                    "list",
                    "--state",
                    "open",
                    "--limit",
                    "30",
                    "--json",
                    "number,title,labels,milestone",
                ],
            )
            self.assertFalse(needs_stdin)

            cmd, needs_stdin = DISPATCH.build_command("issue-view 35", repo, current_branch="main")
            self.assertEqual(
                cmd,
                [
                    "gh",
                    "issue",
                    "view",
                    "35",
                    "--json",
                    "number,title,state,body,labels,milestone,comments",
                ],
            )
            self.assertFalse(needs_stdin)

            cmd, needs_stdin = DISPATCH.build_command("pr-list", repo, current_branch="main")
            self.assertEqual(
                cmd,
                [
                    "gh",
                    "pr",
                    "list",
                    "--state",
                    "open",
                    "--limit",
                    "20",
                    "--json",
                    "number,title,headRefName,isDraft,mergeStateStatus,url",
                ],
            )
            self.assertFalse(needs_stdin)

            cmd, needs_stdin = DISPATCH.build_command(
                "pr-run-log 1234567890", repo, current_branch="main"
            )
            self.assertEqual(cmd, ["__pr_run_log__", "1234567890"])
            self.assertFalse(needs_stdin)

            cmd, needs_stdin = DISPATCH.build_command("git-clean", repo, current_branch="main")
            self.assertEqual(cmd, ["__git_clean__"])
            self.assertFalse(needs_stdin)

    def test_pr_run_log_truncates_to_120_lines_and_validates_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            for bad_id in ("", "abc", "0", "100000000000000"):
                with (
                    self.subTest(bad_id=bad_id),
                    self.assertRaises(DISPATCH.DispatchRejectedError),
                ):
                    DISPATCH.get_pr_run_log(repo, bad_id)

            long_output = "\n".join(f"line-{i}" for i in range(1, 201)) + "\n"
            long_err = "\n".join(f"err-{i}" for i in range(1, 201)) + "\n"
            fake_proc = subprocess.CompletedProcess(
                args=["gh", "run", "view", "987654", "--log-failed"],
                returncode=0,
                stdout=long_output,
                stderr=long_err,
            )
            with mock.patch.object(DISPATCH.subprocess, "run", return_value=fake_proc) as run_mock:
                rc, out, err = DISPATCH.get_pr_run_log(repo, "987654")
            self.assertEqual(rc, 0)
            out_lines = out.splitlines()
            self.assertEqual(len(out_lines), DISPATCH.MAX_RUN_LOG_LINES)
            self.assertEqual(out_lines[0], "line-81")
            self.assertEqual(out_lines[-1], "line-200")
            err_lines = err.splitlines()
            self.assertEqual(len(err_lines), DISPATCH.MAX_RUN_LOG_LINES)
            self.assertEqual(err_lines[0], "err-81")
            self.assertEqual(err_lines[-1], "err-200")
            run_mock.assert_called_once_with(
                ["gh", "run", "view", "987654", "--log-failed"],
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )

    def test_git_clean_refuses_while_staged_active_and_cleans_when_idle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            state_dir = root / "state"
            jobs_dir = state_dir / "jobs"
            job_id = "20261210T120000Z-abcdef01"
            (jobs_dir / job_id).mkdir(parents=True)

            def _git(*git_args: str) -> None:
                proc = subprocess.run(  # noqa: S603
                    ["git", *git_args],  # noqa: S607
                    cwd=repo,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

            _git("init", "-b", "feat/test-clean")
            _git("config", "user.name", "Test User")
            _git("config", "user.email", "test@example.com")
            tracked = repo / "tracked.txt"
            tracked.write_text("clean\n", encoding="utf-8")
            _git("add", "tracked.txt")
            _git("commit", "-m", "init")

            tracked.write_text("dirty\n", encoding="utf-8")
            untracked = repo / "stray.txt"
            untracked.write_text("stray\n", encoding="utf-8")

            (state_dir / "active-pi-nixos.json").write_text(
                json.dumps({"job_id": job_id, "pid": os.getpid()}),
                encoding="utf-8",
            )
            with self.assertRaises(DISPATCH.DispatchRejectedError):
                DISPATCH.clean_repo_worktree(repo, state_root=state_dir)
            with mock.patch.dict(
                os.environ,
                {
                    "SSH_ORIGINAL_COMMAND": "git-clean",
                    "HERMES_RUNNER_REPO": str(repo),
                    "HERMES_STAGED_STATE_DIR": str(state_dir),
                },
            ):
                self.assertEqual(DISPATCH.main(), DISPATCH.EXIT_REJECTED)
            self.assertEqual(tracked.read_text(encoding="utf-8"), "dirty\n")
            self.assertTrue(untracked.is_file())

            (jobs_dir / job_id / "exit_code.txt").write_text("0\n", encoding="utf-8")
            res = DISPATCH.clean_repo_worktree(repo, state_root=state_dir)
            self.assertEqual(res, {"cleaned": True, "branch": "feat/test-clean"})
            self.assertEqual(tracked.read_text(encoding="utf-8"), "clean\n")
            self.assertFalse(untracked.exists())

    def test_staged_coder_script_syntax_and_invariants(self) -> None:
        self.assertTrue(STAGED_CODER_PATH.is_file())
        proc = subprocess.run(  # noqa: S603
            ["bash", "-n", str(STAGED_CODER_PATH)],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = STAGED_CODER_PATH.read_text(encoding="utf-8")
        self.assertNotIn("/mnt/c/Users/", text)
        for required in (
            "sport = :8081",
            "context_length: ${ARBITER_CTX}",
            "enable_thinking: false",
            "chmod -R u+w",
            "scan_diff_for_redactor_corruption",
            "no output produced",
            "env -i",
            'HOME="$eph_home"',
            'GH_CONFIG_DIR="$eph_home/no-gh"',
            "GIT_CONFIG_GLOBAL=/dev/null",
            "git_meta_before.sha256",
            "core.hooksPath=/dev/null",
            "git show origin/main:docs/DECISIONS.md",
            "git show origin/main:ARCHITECTURE.md",
            "Latest ADR on origin/main:",
            "file_read_max_chars: 16000",
            "max_bytes: 10000",
            "threshold: 0.35",
            "threshold_tokens: 22000",
            "exceeds the context window|HTTP 400|repetition loop",
            "STAGE2_BAD",
            "failed.patch",
            "failed-untracked.txt",
            "CHECKOUT_DONE",
            "gh api -X PATCH",
            "sync_branch_with_origin_main() {",
            "merge-base --is-ancestor origin/main HEAD",
            'git -C "$REPO_DIR" -c core.hooksPath=/dev/null merge --no-edit origin/main',
            "diff --name-only --diff-filter=U",
            'git -C "$REPO_DIR" -c core.hooksPath=/dev/null merge --abort',
            'write_state_file "stage.txt" "merge-conflict"',
        ):
            self.assertIn(required, text)

        active_lines = [
            line
            for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        self.assertNotIn("gh pr edit", "\n".join(active_lines))
        for line in active_lines:
            if "merge --no-edit origin/main" in line or "merge --abort" in line:
                self.assertIn("-c core.hooksPath=/dev/null", line)

        self.assertLess(
            text.index("merge --no-edit origin/main"),
            text.index('BASE_HEAD="$(git rev-parse HEAD)"'),
        )
        self.assertLess(
            text.index("sync_branch_with_origin_main || exit 1"),
            text.index('BASE_HEAD="$(git rev-parse HEAD)"'),
        )
        self.assertLess(
            text.index('BASE_HEAD="$(git rev-parse HEAD)"'),
            text.index("# STAGE 2:"),
        )

        stage4_section = text.split("# STAGE 4: COMMIT, PUSH & DRAFT PR", 1)[1]
        self.assertLess(
            stage4_section.index("git add -A"),
            stage4_section.index("assert_no_custody_touch"),
        )
        self.assertIn("git status --porcelain", stage4_section)
        self.assertIn(
            'gh api -X PATCH --silent "repos/${REPO_SLUG}/pulls/${EXISTING_PR_NUM}" -f title="$PR_TITLE"',
            stage4_section,
        )
        self.assertNotIn("gh pr edit", stage4_section)

        preflight_before_dirty = text.split("git status --porcelain", 1)[0]
        preflight_code_lines = [
            line.strip()
            for line in preflight_before_dirty.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        for line in preflight_code_lines:
            if "nix flake metadata" in line:
                self.assertIn("--no-write-lock-file", line)
        self.assertNotIn("nix flake metadata", "\n".join(preflight_code_lines))
        self.assertIn("origin/main:flake.lock", preflight_before_dirty)

        stage2_section = text.split("# STAGE 2:", 1)[1].split("# STAGE 3:", 1)[0]
        self.assertIn('git -C "$REPO_DIR" diff --name-only "$BASE_HEAD" -- flake.nix', stage2_section)
        self.assertIn('timeout 180 nix flake lock "$REPO_DIR"', stage2_section)
        self.assertLess(
            stage2_section.index('timeout 180 nix flake lock "$REPO_DIR"'),
            stage2_section.index("if run_verify; then"),
        )
        run_local_fn = text.split("run_local_hermes() {", 1)[1].split("# STAGE 1:", 1)[0]
        self.assertNotIn("nix flake lock", run_local_fn)

        self.assertIn("preserve_thinking: false", text)
        self.assertNotIn("preserve_thinking: true", text)
        self.assertIn("max_tokens: 8192", text)
        self.assertIn('reasoning_effort: "low"', text)

    def test_apply_patch_rejects_p1_tricks_cquoted_renames_symlinks_binary_and_review_diff_py(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            cmd, needs_stdin = DISPATCH.build_command("apply-patch", repo, current_branch="fix/x")
            self.assertEqual(cmd, ["git", "apply", "-p1", "--index", "--whitespace=nowarn", "-"])
            self.assertTrue(needs_stdin)

            tricky_patches = [
                "--- a/./scripts/check.sh\n+++ b/./scripts/check.sh\n@@ -1 +1 @@\n-a\n+b\n",
                "--- a/scripts//check.sh\n+++ b/scripts//check.sh\n@@ -1 +1 @@\n-a\n+b\n",
                "--- x/scripts/check.sh\n+++ y/scripts/check.sh\n@@ -1 +1 @@\n-a\n+b\n",
                '--- "a/scripts/\\143heck.sh"\n+++ "b/scripts/\\143heck.sh"\n@@ -1 +1 @@\n-a\n+b\n',
                "diff --git a/notes.txt b/scripts/check.sh\nrename from notes.txt\nrename to scripts/check.sh\n",
                "diff --git a/notes.txt b/scripts/review_diff.py\ncopy from notes.txt\ncopy to scripts/review_diff.py\n",
                "diff --git a/link b/link\nnew file mode 120000\nindex 0000000..1234567\n--- /dev/null\n+++ b/link\n@@ -0,0 +1 @@\n+secrets/pi.yaml\n",
                "diff --git a/sub b/sub\nnew file mode 160000\nindex 0000000..1234567\n--- /dev/null\n+++ b/sub\n",
                "diff --git a/bin.dat b/bin.dat\nGIT binary patch\nliteral 1\n",
                "Binary files a/bin.dat and b/bin.dat differ\n",
                "--- a/scripts/review_diff.py\n+++ b/scripts/review_diff.py\n@@ -1 +1 @@\n-a\n+b\n",
            ]
            for patch in tricky_patches:
                with (
                    self.subTest(patch=patch[:50]),
                    self.assertRaises(DISPATCH.DispatchRejectedError),
                ):
                    DISPATCH.validate_patch_content(repo, patch)

    def test_pytest_and_py_compile_reject_flag_injection_and_emit_double_dash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "scripts").mkdir()
            (repo / "scripts" / "sample.py").write_text("x = 1\n", encoding="utf-8")

            for bad_cmd in (
                "pytest -k foo",
                "pytest --override-ini=x=1",
                "py-compile -m",
                "py-compile --bad.py",
            ):
                with (
                    self.subTest(bad_cmd=bad_cmd),
                    self.assertRaises(DISPATCH.DispatchRejectedError),
                ):
                    DISPATCH.build_command(bad_cmd, repo, current_branch="fix/x")

            cmd, needs_stdin = DISPATCH.build_command(
                "py-compile scripts/sample.py", repo, current_branch="fix/x"
            )
            self.assertEqual(cmd, ["python3", "-m", "py_compile", "--", "scripts/sample.py"])
            self.assertFalse(needs_stdin)

    def test_mutating_git_verbs_reject_when_staged_lock_held_or_pid_active(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "fix/lock"], check=True, capture_output=True)  # noqa: S603, S607
            state_dir = root / "state"
            jobs_dir = state_dir / "jobs"
            job_id = "20261210T120000Z-abcdef02"
            (jobs_dir / job_id).mkdir(parents=True)

            valid_patch = "--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n-a\n+b\n"
            verbs = [
                ("git-branch fix/other", None),
                ("apply-patch", valid_patch),
                ("git-commit 'fix: msg'", None),
                ("git-push", None),
                ("git-sync", None),
            ]

            lock_path = state_dir / "active-pi-nixos.lock"
            with lock_path.open("a+", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                for raw_cmd, stdin_text in verbs:
                    env = {
                        "SSH_ORIGINAL_COMMAND": raw_cmd,
                        "HERMES_RUNNER_REPO": str(repo),
                        "HERMES_STAGED_STATE_DIR": str(state_dir),
                    }
                    with (
                        self.subTest(mode="flock", raw_cmd=raw_cmd),
                        mock.patch.dict(os.environ, env),
                        mock.patch("sys.stdin", io.StringIO(stdin_text or "")),
                    ):
                        self.assertEqual(DISPATCH.main(), DISPATCH.EXIT_REJECTED)

            (state_dir / "active-pi-nixos.json").write_text(
                json.dumps({"job_id": job_id, "pid": os.getpid()}),
                encoding="utf-8",
            )
            for raw_cmd, stdin_text in verbs:
                env = {
                    "SSH_ORIGINAL_COMMAND": raw_cmd,
                    "HERMES_RUNNER_REPO": str(repo),
                    "HERMES_STAGED_STATE_DIR": str(state_dir),
                }
                with (
                    self.subTest(mode="pid", raw_cmd=raw_cmd),
                    mock.patch.dict(os.environ, env),
                    mock.patch("sys.stdin", io.StringIO(stdin_text or "")),
                ):
                    self.assertEqual(DISPATCH.main(), DISPATCH.EXIT_REJECTED)


def _extract_bash_function(script_text: str, func_name: str) -> str:
    pattern = re.compile(
        rf"^{re.escape(func_name)}\(\) \{{.*?^\}}",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(script_text)
    assert match is not None, f"Function {func_name!r} not found in {STAGED_CODER_PATH}"
    return match.group(0)


def _run_git(
    cwd: Path, *args: str, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["git", "-C", str(cwd), *args],  # noqa: S607
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _init_behind_main_repo(
    tmp_path: Path, *, conflicting: bool
) -> tuple[Path, Path, str, dict[str, str]]:
    git_env = os.environ.copy()
    git_env.update(
        {
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }
    )

    origin_bare = tmp_path / "origin.git"
    init_proc = subprocess.run(  # noqa: S603
        ["git", "init", "--bare", "-b", "main", str(origin_bare)],  # noqa: S607
        capture_output=True,
        text=True,
        env=git_env,
        check=False,
    )
    assert init_proc.returncode == 0, init_proc.stderr

    repo = tmp_path / "repo"
    clone_proc = subprocess.run(  # noqa: S603
        ["git", "clone", str(origin_bare), str(repo)],  # noqa: S607
        capture_output=True,
        text=True,
        env=git_env,
        check=False,
    )
    assert clone_proc.returncode == 0, clone_proc.stderr

    for key, val in (
        ("user.name", "Test User"),
        ("user.email", "test@example.invalid"),
        ("commit.gpgsign", "false"),
    ):
        cfg = _run_git(repo, "config", key, val, env=git_env)
        assert cfg.returncode == 0, cfg.stderr

    assert _run_git(repo, "checkout", "-B", "main", env=git_env).returncode == 0
    (repo / "shared.txt").write_text("base\n", encoding="utf-8")
    assert _run_git(repo, "add", "shared.txt", env=git_env).returncode == 0
    assert _run_git(repo, "commit", "-m", "base", env=git_env).returncode == 0
    assert _run_git(repo, "push", "-u", "origin", "main", env=git_env).returncode == 0

    branch = "feat/test-sync"
    assert _run_git(repo, "checkout", "-b", branch, env=git_env).returncode == 0
    if conflicting:
        (repo / "shared.txt").write_text("branch-change\n", encoding="utf-8")
        assert _run_git(repo, "add", "shared.txt", env=git_env).returncode == 0
    else:
        (repo / "feature.txt").write_text("feature-change\n", encoding="utf-8")
        assert _run_git(repo, "add", "feature.txt", env=git_env).returncode == 0
    assert _run_git(repo, "commit", "-m", "branch work", env=git_env).returncode == 0
    assert _run_git(repo, "push", "-u", "origin", branch, env=git_env).returncode == 0

    assert _run_git(repo, "checkout", "main", env=git_env).returncode == 0
    if conflicting:
        (repo / "shared.txt").write_text("main-change\n", encoding="utf-8")
        assert _run_git(repo, "add", "shared.txt", env=git_env).returncode == 0
    else:
        (repo / "upstream.txt").write_text("main-change\n", encoding="utf-8")
        assert _run_git(repo, "add", "upstream.txt", env=git_env).returncode == 0
    assert _run_git(repo, "commit", "-m", "advance main", env=git_env).returncode == 0
    assert _run_git(repo, "push", "origin", "main", env=git_env).returncode == 0

    assert _run_git(repo, "checkout", branch, env=git_env).returncode == 0
    assert _run_git(repo, "fetch", "origin", "main", env=git_env).returncode == 0

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    return repo, state_dir, branch, git_env


def _run_staged_coder_sync_helper(
    repo: Path, branch: str, state_dir: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    script_text = STAGED_CODER_PATH.read_text(encoding="utf-8")
    write_state_fn = _extract_bash_function(script_text, "write_state_file")
    sync_fn = _extract_bash_function(script_text, "sync_branch_with_origin_main")
    bash_driver = "\n\n".join(
        [
            write_state_fn,
            sync_fn,
            'REPO_DIR="$1"',
            'BRANCH="$2"',
            'STATE_DIR="$3"',
            'BASE_HEAD=""',
            "sync_branch_with_origin_main",
            'printf "BASE_HEAD=%s\\n" "$BASE_HEAD"',
        ]
    )
    return subprocess.run(  # noqa: S603
        ["bash", "-euo", "pipefail", "-c", bash_driver, "--", str(repo), branch, str(state_dir)],  # noqa: S607
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_sync_branch_with_origin_main_conflict_path(tmp_path: Path) -> None:
    repo, state_dir, branch, git_env = _init_behind_main_repo(
        tmp_path, conflicting=True
    )
    proc = _run_staged_coder_sync_helper(repo, branch, state_dir, git_env)

    assert proc.returncode == 1
    assert (state_dir / "stage.txt").read_text(encoding="utf-8").strip() == "merge-conflict"
    assert (state_dir / "merge_conflicts.txt").read_text(encoding="utf-8").strip() == "shared.txt"
    assert "shared.txt" in proc.stderr
    assert _run_git(repo, "status", "--porcelain", env=git_env).stdout == ""
    assert not (repo / ".git" / "MERGE_HEAD").exists()


def test_sync_branch_with_origin_main_clean_merge_blocks_hooks(tmp_path: Path) -> None:
    repo, state_dir, branch, git_env = _init_behind_main_repo(
        tmp_path, conflicting=False
    )
    sentinel = tmp_path / "post_merge_hook_ran.sentinel"
    post_merge_hook = repo / ".git" / "hooks" / "post-merge"
    post_merge_hook.parent.mkdir(parents=True, exist_ok=True)
    post_merge_hook.write_text(
        f"#!/usr/bin/env bash\ntouch {shlex.quote(str(sentinel))}\n",
        encoding="utf-8",
    )
    post_merge_hook.chmod(0o700)

    pre_merge_head = _run_git(repo, "rev-parse", "HEAD", env=git_env).stdout.strip()
    proc = _run_staged_coder_sync_helper(repo, branch, state_dir, git_env)

    assert proc.returncode == 0, proc.stderr
    assert not sentinel.exists()
    assert (
        _run_git(repo, "merge-base", "--is-ancestor", "origin/main", "HEAD", env=git_env)
        .returncode
        == 0
    )
    post_merge_head = _run_git(repo, "rev-parse", "HEAD", env=git_env).stdout.strip()
    assert post_merge_head != pre_merge_head

    base_head_lines = [
        line.split("=", 1)[1]
        for line in proc.stdout.splitlines()
        if line.startswith("BASE_HEAD=")
    ]
    assert base_head_lines == [post_merge_head]
    assert not (state_dir / "stage.txt").exists()



class TestStagedStatusSummary(unittest.TestCase):
    def _make_job(
        self,
        root: Path,
        *,
        job_id: str = "20261219T054155Z-18761c44",
        exit_code: int | None = None,
        planner: str | None = None,
        run_log: str | None = None,
    ) -> Path:
        job_dir = root / "jobs" / job_id
        job_dir.mkdir(parents=True)
        meta = {
            "job_id": job_id,
            "repo": "pi-nixos",
            "branch": "feat/staged-status-fields",
            "title": "test job",
            "issue": None,
            "pid": 0,
            "pgid": 0,
            "started_at": "2026-12-19T05:41:55Z",
            "state": "running",
        }
        (job_dir / "meta.json").write_text(json.dumps(meta) + "\n", encoding="utf-8")
        (root / "latest").write_text(job_id + "\n", encoding="utf-8")
        if exit_code is not None:
            (job_dir / "exit_code.txt").write_text(f"{exit_code}\n", encoding="utf-8")
        if planner is not None:
            (job_dir / "planner.txt").write_text(planner, encoding="utf-8")
        if run_log is not None:
            (job_dir / "run.log").write_text(run_log, encoding="utf-8")
        return job_dir

    def test_status_pass_path_and_schema(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_job(
                root,
                exit_code=0,
                planner="agy:gemini-4-neon-low\nextra line ignored\n",
                run_log="Stage 2 (attempt 2)\nVerification PASSED\n",
            )
            status = DISPATCH.get_staged_status("", state_root=root)
            self.assertEqual(status["state"], "succeeded")
            self.assertEqual(status["planner"], "agy:gemini-4-neon-low")
            self.assertEqual(status["attempt"], 2)
            self.assertIsInstance(status["log_idle_s"], int)
            self.assertTrue(status["tests_passed"])
            self.assertIsNone(status["last_error_tail"])

    def test_status_missing_run_log(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_job(root, exit_code=0)
            status = DISPATCH.get_staged_status("", state_root=root)
            self.assertIsNone(status["planner"])
            self.assertIsNone(status["attempt"])
            self.assertIsNone(status["log_idle_s"])
            self.assertIsNone(status["tests_passed"])
            self.assertIsNone(status["last_error_tail"])

    def test_status_redacts_secrets_and_parses_failed_state(self) -> None:
        fake_gh = "gh" + "p_" + "A" * 24
        fake_bearer = "Bearer " + "B" * 24
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_job(
                root,
                exit_code=1,
                planner=f"planner {fake_gh}\n",
                run_log=(
                    "WARNING: Stage 2 exited abnormally on attempt 3\n"
                    "Verification FAILED\n"
                    f"ERROR: auth failed token={fake_gh} header={fake_bearer}\n"
                ),
            )
            status = DISPATCH.get_staged_status("", state_root=root)
            self.assertEqual(status["state"], "failed")
            self.assertEqual(status["attempt"], 3)
            self.assertFalse(status["tests_passed"])
            self.assertNotIn(fake_gh, status["planner"] or "")
            self.assertIn("[REDACTED]", status["planner"] or "")
            self.assertNotIn(fake_gh, status["last_error_tail"] or "")
            self.assertNotIn(fake_bearer, status["last_error_tail"] or "")
            self.assertIn("[REDACTED]", status["last_error_tail"] or "")

    def test_status_failed_fallback_tail_without_error_prefix(self) -> None:
        fake_sk = "s" + "k-" + "C" * 24
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._make_job(
                root,
                exit_code=1,
                run_log=f"line1\nline2\nboom {fake_sk}\n",
            )
            status = DISPATCH.get_staged_status("", state_root=root)
            self.assertIsNotNone(status["last_error_tail"])
            self.assertIn("boom [REDACTED]", status["last_error_tail"])
            self.assertNotIn(fake_sk, status["last_error_tail"])

    def test_status_bounds_oversized_run_log(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            filler = ("INFO: noise line " + ("x" * 100) + "\n") * 3000
            tail = "Stage 2 (attempt 4)\nVerification PASSED\n"
            self._make_job(root, exit_code=0, run_log=filler + tail)
            status = DISPATCH.get_staged_status("", state_root=root)
            self.assertEqual(status["attempt"], 4)
            self.assertTrue(status["tests_passed"])
            self.assertIsNone(status["last_error_tail"])


if __name__ == "__main__":
    unittest.main()
