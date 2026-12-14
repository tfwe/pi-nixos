"""Offline unit tests for scripts/wsl/staged_coder_pr_body.py."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import subprocess  # noqa: S404
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = REPO_ROOT / "scripts" / "wsl" / "staged_coder_pr_body.py"

SPEC = importlib.util.spec_from_file_location("staged_coder_pr_body", HELPER_PATH)
assert SPEC is not None and SPEC.loader is not None
PR_BODY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PR_BODY)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), *args],  # noqa: S607
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout


class StagedCoderPrBodyTests(unittest.TestCase):
    def test_render_full_pr_body_with_issue_and_fallback(self) -> None:
        body = PR_BODY.render_pr_body(
            issue_num="87",
            commit_log=(
                "- feat(wsl): wire structured PR body\n"
                "Added Stage 4 overview builder → preserves Unicode — café\n\n"
                "- test(wsl): add unit tests\n"
            ),
            diff_stat=(
                " scripts/wsl/staged-coder.sh | 30 ++++++++++++++++++++++++++----\n"
                " 1 file changed, 26 insertions(+), 4 deletions(-)\n"
            ),
            plan_text="# Plan\n\n1. Add helper module\n2. Wire Stage 4\n",
            stage1_planner="deepseek:deepseek-v4.1-flash",
            stage1_fallback_reason="agy_quota_or_rate_limit",
            stage2_summary="chunked (2 sequential workers)",
        )

        self.assertTrue(body.startswith("Closes #87\n\n## Summary\n"))
        self.assertIn("- feat(wsl): wire structured PR body\n", body)
        self.assertIn("  Added Stage 4 overview builder → preserves Unicode — café\n", body)
        self.assertIn("- test(wsl): add unit tests\n", body)
        self.assertIn("<details><summary>Stage 1 plan excerpt</summary>", body)
        self.assertIn("1. Add helper module", body)
        self.assertIn("## Changes\n```text\n", body)
        self.assertIn("scripts/wsl/staged-coder.sh | 30", body)
        self.assertIn(
            "- [x] Local verification gate (`./scripts/check.sh` / `nix flake check`) passed in Stage 3",
            body,
        )
        self.assertIn(
            "- [x] Stage 4 custody and ADR D-51 redactor/truncation gates passed",
            body,
        )
        self.assertIn("- [ ] Independent fresh-context semantic review of the diff completed", body)
        self.assertIn(
            "- [ ] Deployed via `nixos-rebuild test` and verified live on the Pi (if applicable)",
            body,
        )
        self.assertIn(
            "- [ ] No Tier 1 secrets, IPs, or personal identifiers in tracked files or PR text",
            body,
        )
        self.assertIn("## Orchestrator Metadata\n", body)
        self.assertIn("- Pipeline: staged WSL2 orchestrator (ADR D-59)\n", body)
        self.assertIn(
            "- Stage 1 (Plan): `deepseek:deepseek-v4.1-flash` (fallback: agy_quota_or_rate_limit)\n",
            body,
        )
        self.assertIn("- Stage 2 (Execute): chunked (2 sequential workers)\n", body)

    def test_render_omits_closes_when_issue_empty_and_handles_empty_inputs(self) -> None:
        body = PR_BODY.render_pr_body(
            issue_num="",
            commit_log="",
            diff_stat="",
            plan_text="   \n\n  ",
            stage1_planner="agy:gemini-4-neon-low",
            stage1_fallback_reason="",
            stage2_summary="ephemeral headless `hermes`",
        )

        self.assertNotIn("Closes #", body)
        self.assertTrue(body.startswith("## Summary\n"))
        self.assertIn("- Automated staged-coder change.\n", body)
        self.assertNotIn("<details>", body)
        self.assertIn("## Changes\n- (no diff stat available)\n", body)
        self.assertNotIn("(fallback:", body)
        self.assertIn("- Stage 1 (Plan): `agy:gemini-4-neon-low`\n", body)

    def test_render_plan_excerpt_truncation_lines_and_chars(self) -> None:
        many_lines = "\n".join(f"Step {i}: implement change" for i in range(1, 20))
        by_lines = PR_BODY.render_pr_body(
            plan_text=many_lines,
            max_plan_lines=3,
            max_plan_chars=5000,
        )
        self.assertIn("Step 1: implement change", by_lines)
        self.assertIn("Step 3: implement change", by_lines)
        self.assertNotIn("Step 4: implement change", by_lines)
        self.assertIn("... (truncated)", by_lines)

        by_chars = PR_BODY.render_pr_body(
            plan_text="A" * 200 + "\n" + "B" * 200,
            max_plan_lines=25,
            max_plan_chars=50,
        )
        self.assertIn("A" * 50, by_chars)
        self.assertNotIn("A" * 51, by_chars)
        self.assertNotIn("BBB", by_chars)
        self.assertIn("... (truncated)", by_chars)

    def test_render_total_body_char_cap(self) -> None:
        huge_log = "\n".join(f"- commit {i}: {'x' * 80}" for i in range(60))
        body = PR_BODY.render_pr_body(
            issue_num="99",
            commit_log=huge_log,
            diff_stat=" file.py | 100 ++++++++++\n",
            plan_text="Step 1\nStep 2\n",
            stage1_planner="agy:gemini-4-neon-low",
            stage2_summary="monolithic",
            max_total_chars=600,
        )
        self.assertLessEqual(len(body), 600)
        self.assertTrue(body.endswith("\n... (truncated)\n"))

    def test_cli_end_to_end_with_temp_git_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()

            _git(repo, "init")
            _git(repo, "config", "user.name", "Test Bot")
            _git(repo, "config", "user.email", "test@example.invalid")

            target = repo / "hello.txt"
            target.write_text("base\n", encoding="utf-8")
            _git(repo, "add", "hello.txt")
            _git(repo, "commit", "-m", "chore: base commit")
            base_head = _git(repo, "rev-parse", "HEAD").strip()

            target.write_text("base\nupdated → café\n", encoding="utf-8")
            _git(repo, "add", "hello.txt")
            _git(
                repo,
                "commit",
                "-m",
                "feat: add greeting — café",
                "-m",
                "Explain why → UTF-8 works cleanly.",
            )

            plan_md = tmp_path / "plan.md"
            plan_md.write_text("# Stage 1 Plan\n\n- Update hello.txt\n- Verify output\n", encoding="utf-8")

            out_file = tmp_path / "pr_body.md"
            rc = PR_BODY.main(
                [
                    "--issue-num",
                    "123",
                    "--repo-dir",
                    str(repo),
                    "--base-head",
                    base_head,
                    "--plan-md",
                    str(plan_md),
                    "--stage1-planner",
                    "agy:gemini-4-neon-low",
                    "--stage1-fallback-reason",
                    "",
                    "--stage2-summary",
                    "ephemeral headless `hermes`",
                    "--output",
                    str(out_file),
                ]
            )
            self.assertEqual(rc, 0)
            rendered = out_file.read_text(encoding="utf-8")
            self.assertTrue(rendered.startswith("Closes #123\n\n## Summary\n"))
            self.assertIn("- feat: add greeting — café", rendered)
            self.assertIn("  Explain why → UTF-8 works cleanly.", rendered)
            self.assertIn("- Update hello.txt", rendered)
            self.assertIn("hello.txt | 1 +", rendered)
            self.assertIn("- Stage 1 (Plan): `agy:gemini-4-neon-low`", rendered)
            self.assertIn("- Stage 2 (Execute): ephemeral headless `hermes`", rendered)

            stdout_buf = io.StringIO()
            with contextlib.redirect_stdout(stdout_buf):
                rc_stdout = PR_BODY.main(
                    [
                        "--repo-dir",
                        str(repo),
                        "--base-head",
                        base_head,
                        "--stage1-planner",
                        "local:qwen4",
                        "--stage2-summary",
                        "chunked",
                    ]
                )
            self.assertEqual(rc_stdout, 0)
            self.assertEqual(stdout_buf.getvalue().startswith("## Summary\n"), True)

    def test_tier1_hygiene_drops_plan_excerpt_and_redacts_commit_log(self) -> None:
        fake_ts_key = "tskey" + "-auth-k12345CNTRL-secret999"
        fake_ts_ip = ".".join(["100", "90", "42", "7"])
        fake_lan_ip = ".".join(["192", "168", "1", "42"])
        fake_mac = ":".join(["aa", "bb", "cc", "dd", "ee", "ff"])
        fake_ts_host = "pi-node." + "example-tailnet.ts" + ".net"

        body = PR_BODY.render_pr_body(
            issue_num="87",
            commit_log=(
                f"- fix(net): reach {fake_lan_ip}, {fake_ts_ip}, {fake_mac}, {fake_ts_host}\n"
                "Keep loopback 127.0.0.1 and CGNAT 100.64.0.0/10 untouched\n"
            ),
            plan_text=f"Step 1: use {fake_ts_key} on {fake_ts_ip}\n",
            stage1_planner="agy:gemini-4-neon-low",
            stage2_summary="monolithic",
        )

        self.assertNotIn("<details>", body)
        self.assertIn("Stage 1 plan excerpt omitted (Tier 1 hygiene filter triggered).", body)
        for leak in (fake_ts_key, fake_ts_ip, fake_lan_ip, fake_mac, fake_ts_host):
            self.assertNotIn(leak, body)
        self.assertIn("[REDACTED-TIER1]", body)
        self.assertIn("127.0.0.1", body)
        self.assertIn("100.64.0.0/10", body)

    def test_tier1_hygiene_redacts_stage1_planner_and_fallback(self) -> None:
        fake_ts_host = "pi-node." + "example-tailnet.ts" + ".net"
        fake_lan_ip = ".".join(["192", "168", "1", "42"])

        body = PR_BODY.render_pr_body(
            stage1_planner=f"local:{fake_ts_host}",
            stage1_fallback_reason=f"timeout reaching {fake_lan_ip}",
            stage2_summary="monolithic",
        )

        self.assertNotIn(fake_ts_host, body)
        self.assertNotIn(fake_lan_ip, body)
        self.assertIn("- Stage 1 (Plan): `local:[REDACTED-TIER1]` (fallback: timeout reaching [REDACTED-TIER1])", body)

    def test_verification_checkboxes_respect_gate_flags(self) -> None:
        body = PR_BODY.render_pr_body(
            stage3_verified=False,
            stage4_gates_passed=False,
        )
        self.assertIn(
            "- [ ] Local verification gate (`./scripts/check.sh` / `nix flake check`) passed in Stage 3",
            body,
        )
        self.assertIn(
            "- [ ] Stage 4 custody and ADR D-51 redactor/truncation gates passed",
            body,
        )

    def test_setup_hermes_runner_installs_pr_body_helper(self) -> None:
        setup_sh = (REPO_ROOT / "scripts" / "wsl" / "setup-hermes-runner.sh").read_text(encoding="utf-8")
        self.assertIn(
            'install -o root -g root -m 0755 "$SCRIPT_DIR/staged_coder_pr_body.py" '
            '"$(dirname "$DISPATCH_DST")/staged_coder_pr_body.py"',
            setup_sh,
        )


if __name__ == "__main__":
    unittest.main()
