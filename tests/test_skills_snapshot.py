"""Unit tests for modules/watchdogs/hermes-state-snapshot.py (stdlib unittest, pytest-compatible)."""

from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "modules" / "watchdogs" / "hermes-state-snapshot.py"


def _load_snapshot_module():
    spec = importlib.util.spec_from_file_location("hermes_state_snapshot_under_test", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


snap = _load_snapshot_module()

NOW_EPOCH = time.time()
DAY_SECS = 86_400


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
        ["git", "-C", str(repo), *args],  # noqa: S607  # fixed system binary resolved on PATH
        capture_output=True,
        text=True,
        check=True,
        env=merged_env,
    )


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Hermes Test")
    _git(repo, "config", "user.email", "hermes-test@example.invalid")
    (repo / ".gitkeep").write_text("", encoding="utf-8")
    _git(repo, "add", ".gitkeep")
    _git(
        repo,
        "commit",
        "-m",
        "init: skills-mutable test repo",
        env={
            "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
            "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
        },
    )


def _run_main(argv: list[str], *, now: float = NOW_EPOCH) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
        rc = snap.main(argv, now=now)
    return rc, out.getvalue(), err.getvalue()


class SkillLintTests(unittest.TestCase):
    def test_clean_skill_passes_lint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prefix_dir = tmp_path / "var_lib_hermes"
            prefix_dir.mkdir()
            existing_file = prefix_dir / "facts.yaml"
            existing_file.write_text("ok: true\n", encoding="utf-8")

            skill = tmp_path / "SKILL.md"
            skill.write_text(
                "\n".join(
                    [
                        "---",
                        "name: clean-skill",
                        "description: Clean test skill.",
                        "---",
                        f"- Read `{existing_file}` before answering.",
                        "- Endpoint `/v3/search` fallback is allowed.",
                        f"- Checkpoint template `{prefix_dir}/tasks/<slug>.md`.",
                        f"- Docs https://example.com{prefix_dir}/ignored-url-path",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            violations = snap.lint_file(
                skill,
                "clean/SKILL.md",
                checkable_prefixes=(f"{prefix_dir}/",),
            )
            self.assertEqual(violations, [])

    def test_forbidden_sm_search_caught(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            skill = Path(tmp) / "SKILL.md"
            skill.write_text("Run `sm-search --list` to check memory.\n", encoding="utf-8")
            violations = snap.lint_file(skill, "bad/SKILL.md", skip_path_check=True)
            self.assertEqual([v.rule for v in violations], ["forbidden-sm-search"])
            self.assertEqual(violations[0].line, 1)

    def test_forbidden_bare_tilde_caught(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            skill = Path(tmp) / "SKILL.md"
            skill.write_text(
                "Read ~/resume/facts.yaml and `~/.hermes/config.yaml`.\n",
                encoding="utf-8",
            )
            violations = snap.lint_file(skill, "bad/SKILL.md", skip_path_check=True)
            self.assertEqual([v.rule for v in violations], ["forbidden-bare-tilde"])

    def test_forbidden_proc_environ_caught(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            skill = Path(tmp) / "SKILL.md"
            skill.write_text(
                "Never read /proc/*/environ\nAlso avoid /proc/1234/environ\nOr /proc/self/environ\n",
                encoding="utf-8",
            )
            violations = snap.lint_file(skill, "bad/SKILL.md", skip_path_check=True)
            self.assertEqual([v.rule for v in violations], ["forbidden-proc-environ"] * 3)

    def test_forbidden_run_secrets_caught(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            skill = Path(tmp) / "SKILL.md"
            skill.write_text(
                "Do not inspect /run/secrets/hermes_env\nNor /run/secrets/ directly.\n",
                encoding="utf-8",
            )
            violations = snap.lint_file(skill, "bad/SKILL.md", skip_path_check=True)
            self.assertEqual([v.rule for v in violations], ["forbidden-run-secrets"] * 2)

    def test_broken_abs_path_caught_when_missing_under_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prefix_dir = tmp_path / "hermes_root"
            prefix_dir.mkdir()
            present = prefix_dir / "present.txt"
            present.write_text("ok", encoding="utf-8")
            missing = prefix_dir / "missing.txt"

            skill = tmp_path / "SKILL.md"
            skill.write_text(
                f"Existing: {present}\nBroken: ({missing}).\n",
                encoding="utf-8",
            )
            violations = snap.lint_file(
                skill,
                "paths/SKILL.md",
                checkable_prefixes=(f"{prefix_dir}/",),
            )
            self.assertEqual([v.rule for v in violations], ["broken-abs-path"])
            self.assertEqual(violations[0].line, 2)
            self.assertIn(str(missing), violations[0].detail)

    def test_line_ceiling_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            skill = Path(tmp) / "SKILL.md"
            skill.write_text("\n".join(["ok"] * 10) + "\n", encoding="utf-8")
            self.assertEqual(
                snap.lint_file(skill, "cap/SKILL.md", max_lines=10, skip_path_check=True),
                [],
            )
            skill.write_text("\n".join(["ok"] * 11) + "\n", encoding="utf-8")
            violations = snap.lint_file(skill, "cap/SKILL.md", max_lines=10, skip_path_check=True)
            self.assertEqual([v.rule for v in violations], ["line-ceiling"])


class SnapshotWorkflowTests(unittest.TestCase):
    def test_valid_dirty_skill_commits_and_second_run_is_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "skills-mutable"
            _init_repo(repo)

            skill = repo / "ops" / "clean-check" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("# Clean Check\nAll clear.\n", encoding="utf-8")

            rc, out, err = _run_main(["--repo", str(repo), "--skip-path-check"])
            self.assertEqual(rc, 0, err)
            self.assertIn("committed=1 archived=0", out)
            self.assertEqual(_git(repo, "status", "--porcelain").stdout.strip(), "")
            commit_msg = _git(repo, "log", "-1", "--pretty=%s").stdout.strip()
            self.assertIn("ops/clean-check/SKILL.md", commit_msg)

            rc2, out2, err2 = _run_main(["--repo", str(repo), "--skip-path-check"])
            self.assertEqual(rc2, 0, err2)
            self.assertIn("no changes", out2)

    def test_invalid_dirty_skill_fails_and_aborts_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "skills-mutable"
            _init_repo(repo)
            before_head = _git(repo, "rev-parse", "HEAD").stdout.strip()

            skill = repo / "ops" / "broken" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("Run sm-search --chunks test\n", encoding="utf-8")

            rc, _, err = _run_main(["--repo", str(repo), "--skip-path-check"])
            self.assertEqual(rc, 1)
            self.assertIn("forbidden-sm-search", err)
            self.assertIn("SKILLS_LINT_FAIL", err)
            after_head = _git(repo, "rev-parse", "HEAD").stdout.strip()
            self.assertEqual(before_head, after_head)
            self.assertNotEqual(_git(repo, "status", "--porcelain").stdout.strip(), "")

    def test_preexisting_legacy_skill_not_blocked_by_default_but_caught_by_lint_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "skills-mutable"
            _init_repo(repo)

            legacy = repo / "legacy" / "old-skill" / "SKILL.md"
            legacy.parent.mkdir(parents=True)
            legacy.write_text("Use ~/notes/todo.md\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "legacy skill")

            rc, out, err = _run_main(["--repo", str(repo), "--skip-path-check"])
            self.assertEqual(rc, 0, err)
            self.assertIn("no changes", out)

            rc_all, _, err_all = _run_main(
                ["--repo", str(repo), "--skip-path-check", "--lint-all"]
            )
            self.assertEqual(rc_all, 1)
            self.assertIn("forbidden-bare-tilde", err_all)

    def test_stale_skill_archived_after_30_days_and_revertible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "skills-mutable"
            _init_repo(repo)

            skill_dir = repo / "career" / "stale-helper"
            skill_dir.mkdir(parents=True)
            skill_file = skill_dir / "SKILL.md"
            skill_file.write_text("# Stale Helper\nUnused.\n", encoding="utf-8")

            old_ts = NOW_EPOCH - (45 * DAY_SECS)
            old_iso = "2020-01-01T00:00:00Z"
            _git(repo, "add", "-A")
            _git(
                repo,
                "commit",
                "-m",
                "add stale helper",
                env={"GIT_AUTHOR_DATE": old_iso, "GIT_COMMITTER_DATE": old_iso},
            )
            os.utime(skill_file, (old_ts, old_ts))

            rc, out, err = _run_main(["--repo", str(repo), "--skip-path-check"])
            self.assertEqual(rc, 0, err)
            self.assertIn("committed=0 archived=1", out)
            self.assertFalse(skill_dir.exists())
            self.assertFalse((repo / "career").exists())  # empty parent pruned
            archived_skill = repo / ".archive" / "career" / "stale-helper" / "SKILL.md"
            self.assertTrue(archived_skill.is_file())

            last_msg = _git(repo, "log", "-1", "--pretty=%s").stdout.strip()
            self.assertTrue(last_msg.startswith("archive: move unused skills (>30d) to .archive/:"))

            # Verify git revert cleanly restores the archived skill.
            _git(repo, "revert", "--no-edit", "HEAD")
            self.assertTrue(skill_file.is_file())
            self.assertFalse(archived_skill.exists())

    def test_fresh_mtime_prevents_archiving_and_atime_alone_does_not(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "skills-mutable"
            _init_repo(repo)

            old_iso = "2020-01-01T00:00:00Z"

            fresh_dir = repo / "career" / "recently-edited"
            fresh_dir.mkdir(parents=True)
            fresh_file = fresh_dir / "SKILL.md"
            fresh_file.write_text("# Recently Edited\n", encoding="utf-8")

            stale_dir = repo / "career" / "only-read-by-sync"
            stale_dir.mkdir(parents=True)
            stale_file = stale_dir / "SKILL.md"
            stale_file.write_text("# Only Read By Sync\n", encoding="utf-8")

            _git(repo, "add", "-A")
            _git(
                repo,
                "commit",
                "-m",
                "add old-commit skills",
                env={"GIT_AUTHOR_DATE": old_iso, "GIT_COMMITTER_DATE": old_iso},
            )

            recent_mtime = NOW_EPOCH - (2 * DAY_SECS)
            old_atime = NOW_EPOCH - (60 * DAY_SECS)
            os.utime(fresh_file, (old_atime, recent_mtime))

            old_mtime = NOW_EPOCH - (45 * DAY_SECS)
            recent_atime = NOW_EPOCH - (1 * DAY_SECS)
            os.utime(stale_file, (recent_atime, old_mtime))

            rc, out, err = _run_main(["--repo", str(repo), "--skip-path-check"])
            self.assertEqual(rc, 0, err)
            self.assertIn("committed=0 archived=1", out)
            self.assertTrue(fresh_file.is_file())
            self.assertFalse(stale_file.exists())
            self.assertTrue((repo / ".archive" / "career" / "only-read-by-sync" / "SKILL.md").is_file())

    def test_archive_collision_uses_date_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "skills-mutable"
            _init_repo(repo)

            existing_archive = repo / ".archive" / "ops" / "dup-skill" / "SKILL.md"
            existing_archive.parent.mkdir(parents=True)
            existing_archive.write_text("# Older Archive\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "seed archive collision")

            skill_dir = repo / "ops" / "dup-skill"
            skill_dir.mkdir(parents=True)
            skill_file = skill_dir / "SKILL.md"
            skill_file.write_text("# Active Dup\n", encoding="utf-8")
            old_ts = NOW_EPOCH - (40 * DAY_SECS)
            old_iso = "2020-01-01T00:00:00Z"
            _git(repo, "add", "-A")
            _git(
                repo,
                "commit",
                "-m",
                "add dup skill",
                env={"GIT_AUTHOR_DATE": old_iso, "GIT_COMMITTER_DATE": old_iso},
            )
            os.utime(skill_file, (old_ts, old_ts))

            rc, out, err = _run_main(["--repo", str(repo), "--skip-path-check"])
            self.assertEqual(rc, 0, err)
            self.assertIn("archived=1", out)
            suffixed = list((repo / ".archive" / "ops").glob("dup-skill-*"))
            self.assertEqual(len(suffixed), 1)
            self.assertTrue((suffixed[0] / "SKILL.md").is_file())

    def test_dry_run_makes_no_git_or_file_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "skills-mutable"
            _init_repo(repo)

            stale_dir = repo / "ops" / "old"
            stale_dir.mkdir(parents=True)
            stale_file = stale_dir / "SKILL.md"
            stale_file.write_text("# Old\n", encoding="utf-8")
            old_ts = NOW_EPOCH - (45 * DAY_SECS)
            old_iso = "2020-01-01T00:00:00Z"
            _git(repo, "add", "-A")
            _git(
                repo,
                "commit",
                "-m",
                "add old",
                env={"GIT_AUTHOR_DATE": old_iso, "GIT_COMMITTER_DATE": old_iso},
            )
            os.utime(stale_file, (old_ts, old_ts))

            dirty_file = repo / "ops" / "new" / "SKILL.md"
            dirty_file.parent.mkdir(parents=True)
            dirty_file.write_text("# New\n", encoding="utf-8")

            before_head = _git(repo, "rev-parse", "HEAD").stdout.strip()
            rc, out, err = _run_main(["--repo", str(repo), "--skip-path-check", "--dry-run"])
            self.assertEqual(rc, 0, err)
            self.assertIn("[dry-run] would commit:", out)
            self.assertIn("[dry-run] would archive:", out)
            self.assertEqual(_git(repo, "rev-parse", "HEAD").stdout.strip(), before_head)
            self.assertTrue(stale_file.is_file())
            self.assertFalse((repo / ".archive").exists())

    def test_missing_git_repo_fails_loudly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            non_repo = Path(tmp) / "not-a-repo"
            non_repo.mkdir()
            rc, _, err = _run_main(["--repo", str(non_repo)])
            self.assertEqual(rc, 1)
            self.assertIn("ERROR:", err)

    def test_combined_snapshot_and_archive_in_single_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "skills-mutable"
            _init_repo(repo)

            stale_dir = repo / "ops" / "stale-skill"
            stale_dir.mkdir(parents=True)
            stale_file = stale_dir / "SKILL.md"
            stale_file.write_text("# Stale\n", encoding="utf-8")
            old_ts = NOW_EPOCH - (45 * DAY_SECS)
            old_iso = "2020-01-01T00:00:00Z"
            _git(repo, "add", "-A")
            _git(
                repo,
                "commit",
                "-m",
                "add stale skill",
                env={"GIT_AUTHOR_DATE": old_iso, "GIT_COMMITTER_DATE": old_iso},
            )
            os.utime(stale_file, (old_ts, old_ts))

            fresh_file = repo / "ops" / "fresh-skill" / "SKILL.md"
            fresh_file.parent.mkdir(parents=True)
            fresh_file.write_text("# Fresh\n", encoding="utf-8")

            rc, out, err = _run_main(["--repo", str(repo), "--skip-path-check"])
            self.assertEqual(rc, 0, err)
            self.assertIn("committed=1 archived=1", out)
            self.assertTrue(fresh_file.is_file())
            self.assertTrue((repo / ".archive" / "ops" / "stale-skill" / "SKILL.md").is_file())
            log_msgs = _git(repo, "log", "-2", "--pretty=%s").stdout.splitlines()
            self.assertTrue(log_msgs[0].startswith("archive:"))
            self.assertTrue(log_msgs[1].startswith("snapshot("))

    def test_binary_file_and_rename_delete_status_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "skills-mutable"
            _init_repo(repo)

            first = repo / "ops" / "renamed-skill" / "SKILL.md"
            first.parent.mkdir(parents=True)
            first.write_text("# Renamed\n", encoding="utf-8")
            bin_file = repo / "ops" / "renamed-skill" / "blob.bin"
            bin_file.write_bytes(b"\x00\x01\x02")
            self.assertEqual(snap.lint_file(bin_file, "blob.bin", skip_path_check=True), [])
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "seed rename")

            second = repo / "ops" / "moved-skill" / "SKILL.md"
            second.parent.mkdir(parents=True)
            _git(repo, "mv", "ops/renamed-skill/SKILL.md", "ops/moved-skill/SKILL.md")
            _git(repo, "rm", "ops/renamed-skill/blob.bin")

            rc, out, err = _run_main(["--repo", str(repo), "--skip-path-check"])
            self.assertEqual(rc, 0, err)
            self.assertIn("committed=1 archived=0", out)
            self.assertEqual(_git(repo, "status", "--porcelain").stdout.strip(), "")

    def test_concurrent_runs_serialize_cleanly_without_git_lock_error(self) -> None:
        import concurrent.futures

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "skills-mutable"
            _init_repo(repo)

            skill = repo / "ops" / "concurrent" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("# Concurrent\nClean skill.\n", encoding="utf-8")

            def _run_subprocess() -> subprocess.CompletedProcess[str]:
                return subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
                    [sys.executable, str(SCRIPT_PATH), "--repo", str(repo), "--skip-path-check"],
                    capture_output=True,
                    text=True,
                    check=False,
                )

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                fut1 = pool.submit(_run_subprocess)
                fut2 = pool.submit(_run_subprocess)
                res1 = fut1.result()
                res2 = fut2.result()

            self.assertEqual(res1.returncode, 0, res1.stderr)
            self.assertEqual(res2.returncode, 0, res2.stderr)
            outputs = [res1.stdout.strip(), res2.stdout.strip()]
            self.assertTrue(any("committed=1 archived=0" in o for o in outputs), outputs)
            self.assertTrue(any("no changes" in o for o in outputs), outputs)
            self.assertEqual(_git(repo, "status", "--porcelain").stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
