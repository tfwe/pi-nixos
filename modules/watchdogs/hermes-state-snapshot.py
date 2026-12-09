#!/usr/bin/env python3
"""Pre-commit skill linter, 30-day archive cap, and snapshot committer for skills-mutable."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import os
import re
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

DEFAULT_REPO = Path("/var/lib/hermes/skills-mutable")
DEFAULT_MAX_LINES = 200
DEFAULT_ARCHIVE_DAYS = 30
ARCHIVE_DIR_NAME = ".archive"
CHECKABLE_PATH_PREFIXES = (
    "/var/lib/hermes/",
    "/var/lib/hermes-shared/",
    "/etc/",
    "/usr/bin/",
    "/run/current-system/",
)

URL_RE = re.compile(r"https?://\S+")
ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.-])(/[A-Za-z0-9._/@:+~*?<>\{\}\$\[\]-]+)")
PLACEHOLDER_TOKENS = ("*", "?", "<", ">", "{", "}", "$", "[", "]", "...")

LINE_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "forbidden-sm-search",
        re.compile(r"\bsm-search\b"),
        "use native supermemory_* plugin tools instead of sm-search CLI",
    ),
    (
        "forbidden-bare-tilde",
        re.compile(r"(?<![A-Za-z0-9_.-])~/"),
        "avoid bare ~/ paths (use explicit /var/lib/hermes/ or /var/lib/hermes-shared/ paths)",
    ),
    (
        "forbidden-proc-environ",
        re.compile(r"/proc/(?:[0-9]+|\*|self|[^/\s]+)/environ\b"),
        "probing /proc/*/environ is forbidden",
    ),
    (
        "forbidden-run-secrets",
        re.compile(r"/run/secrets(?:/|\b)"),
        "referencing /run/secrets paths in skills is forbidden",
    ),
)


@dataclass(frozen=True)
class Violation:
    rel_path: str
    line: int
    rule: str
    detail: str

    def format(self) -> str:
        return f"{self.rel_path}:{self.line}: [{self.rule}] {self.detail}"


def run_git(
    repo: Path,
    args: Sequence[str],
    *,
    git_bin: str = "git",
) -> subprocess.CompletedProcess[str]:
    """Execute a git command against repo, raising CalledProcessError on failure."""
    return subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
        [git_bin, "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _git_identity_args(repo: Path, *, git_bin: str) -> list[str]:
    """Return fallback -c identity flags only when git user.name/email are unset."""
    args: list[str] = []
    for key, fallback in (("user.name", "Hermes Pi"), ("user.email", "hermes@pi.local")):
        proc = subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
            [git_bin, "-C", str(repo), "config", "--get", key],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            args.extend(["-c", f"{key}={fallback}"])
    return args


def _is_ignored_rel(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    if not parts:
        return True
    if parts[0] in (".git", ARCHIVE_DIR_NAME):
        return True
    return Path(rel_path).name == ".gitkeep"


def get_changed_files(
    repo: Path,
    *,
    git_bin: str = "git",
) -> tuple[list[str], list[Path]]:
    """Return (all_dirty_rel_paths, lint_candidate_abs_paths) from git status --porcelain -z."""
    proc = subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
        [git_bin, "-C", str(repo), "status", "--porcelain", "-z", "--untracked-files=all"],
        capture_output=True,
        text=False,
        check=True,
    )
    raw_entries = [e for e in proc.stdout.split(b"\x00") if e]
    dirty_all: list[str] = []
    lint_candidates: list[Path] = []
    seen_candidates: set[Path] = set()

    idx = 0
    while idx < len(raw_entries):
        entry = raw_entries[idx].decode("utf-8", errors="surrogateescape")
        idx += 1
        if len(entry) < 4:
            continue
        xy = entry[:2]
        rel = entry[3:]
        dirty_all.append(rel)

        # Renames/copies emit destination first, then source NUL-terminated.
        if ("R" in xy or "C" in xy) and idx < len(raw_entries):
            src_rel = raw_entries[idx].decode("utf-8", errors="surrogateescape")
            dirty_all.append(src_rel)
            idx += 1

        if "D" in xy or _is_ignored_rel(rel):
            continue

        candidate = repo / rel
        if candidate.is_file() and candidate not in seen_candidates:
            seen_candidates.add(candidate)
            lint_candidates.append(candidate)

    return dirty_all, lint_candidates


def collect_all_lint_files(repo: Path) -> list[Path]:
    """Collect all non-archived regular files in repo for --lint-all audits."""
    files: list[Path] = []
    for root, dirs, filenames in os.walk(repo):
        dirs[:] = sorted(d for d in dirs if d not in (".git", ARCHIVE_DIR_NAME))
        for fname in sorted(filenames):
            if fname == ".gitkeep":
                continue
            fpath = Path(root) / fname
            if fpath.is_file():
                files.append(fpath)
    return files


def _iter_checkable_abs_paths(
    line: str,
    checkable_prefixes: Sequence[str],
) -> list[str]:
    cleaned = URL_RE.sub(" ", line)
    paths: list[str] = []
    for match in ABS_PATH_RE.finditer(cleaned):
        candidate = match.group(1).rstrip(".,;:!?)'\"`")
        if not candidate:
            continue
        if not any(candidate.startswith(prefix) for prefix in checkable_prefixes):
            continue
        if any(tok in candidate for tok in PLACEHOLDER_TOKENS):
            continue
        paths.append(candidate)
    return paths


def lint_file(
    path: Path,
    rel_path: str,
    *,
    max_lines: int = DEFAULT_MAX_LINES,
    checkable_prefixes: Sequence[str] = CHECKABLE_PATH_PREFIXES,
    skip_path_check: bool = False,
) -> list[Violation]:
    """Run zero-token mechanical lint checks on a single skill or helper file."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return [Violation(rel_path, 1, "read-error", f"cannot read file: {exc}")]

    if b"\x00" in raw:
        return []

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return []

    lines = text.splitlines()
    violations: list[Violation] = []

    if len(lines) > max_lines:
        violations.append(
            Violation(
                rel_path,
                max_lines + 1,
                "line-ceiling",
                f"{len(lines)} lines exceeds ceiling of {max_lines}",
            )
        )

    for lineno, line in enumerate(lines, start=1):
        for rule_name, pattern, detail in LINE_RULES:
            if pattern.search(line):
                violations.append(Violation(rel_path, lineno, rule_name, detail))

        if not skip_path_check:
            for abs_path in _iter_checkable_abs_paths(line, checkable_prefixes):
                try:
                    os.stat(abs_path)
                except PermissionError:
                    continue
                except OSError:
                    violations.append(
                        Violation(
                            rel_path,
                            lineno,
                            "broken-abs-path",
                            f"referenced path does not exist: {abs_path}",
                        )
                    )

    return violations


def _format_snapshot_message(dirty_paths: Sequence[str], now: float) -> str:
    stamp = dt.datetime.fromtimestamp(now, tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    unique = sorted(set(dirty_paths))
    shown = ", ".join(unique[:3])
    extra = f" (+{len(unique) - 3} more)" if len(unique) > 3 else ""
    msg = f"snapshot({stamp}): {shown}{extra}"
    if len(msg) > 120:
        msg = msg[:117] + "..."
    return msg


def commit_snapshot(
    repo: Path,
    dirty_paths: Sequence[str],
    *,
    now: float,
    git_bin: str = "git",
    dry_run: bool = False,
) -> bool:
    """Stage and commit dirty skills-mutable changes with a 1-line rationale."""
    if not dirty_paths:
        return False
    msg = _format_snapshot_message(dirty_paths, now)
    if dry_run:
        print(f"[dry-run] would commit: {msg}")
        return True
    run_git(repo, ["add", "-A"], git_bin=git_bin)
    id_args = _git_identity_args(repo, git_bin=git_bin)
    run_git(repo, [*id_args, "commit", "-m", msg], git_bin=git_bin)
    return True


def _discover_skill_dirs(repo: Path) -> list[Path]:
    skill_dirs: list[Path] = []
    for root, dirs, filenames in os.walk(repo):
        dirs[:] = sorted(d for d in dirs if d not in (".git", ARCHIVE_DIR_NAME))
        cur = Path(root)
        if cur != repo and "SKILL.md" in filenames:
            skill_dirs.append(cur)
            dirs[:] = []
    return sorted(skill_dirs, key=lambda p: p.relative_to(repo).as_posix())


def _skill_last_used_epoch(repo: Path, skill_dir: Path, *, git_bin: str) -> float:
    # Exclude st_atime: skills-mutable-drive-sync (6h) and git status read SKILL.md under relatime.
    fs_latest = 0.0
    for fpath in skill_dir.rglob("*"):
        if fpath.is_file():
            st = fpath.stat()
            fs_latest = max(fs_latest, st.st_mtime)

    rel_dir = skill_dir.relative_to(repo).as_posix()
    proc = run_git(repo, ["log", "-1", "--format=%ct", "--", rel_dir], git_bin=git_bin)
    git_ts = float(proc.stdout.strip()) if proc.stdout.strip() else 0.0
    return max(fs_latest, git_ts)


def _unique_archive_dest(repo: Path, rel_dir: str, now: float) -> Path:
    base = repo / ARCHIVE_DIR_NAME / rel_dir
    if not base.exists():
        return base
    date_tag = dt.datetime.fromtimestamp(now, tz=dt.UTC).strftime("%Y%m%d")
    candidate = base.parent / f"{base.name}-{date_tag}"
    if not candidate.exists():
        return candidate
    suffix = 2
    while True:
        numbered = base.parent / f"{base.name}-{date_tag}-{suffix}"
        if not numbered.exists():
            return numbered
        suffix += 1


def _prune_empty_parents(start_dir: Path, stop_root: Path) -> None:
    cur = start_dir
    while cur != stop_root and stop_root in cur.parents:
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def archive_stale_skills(
    repo: Path,
    *,
    dirty_paths: Sequence[str],
    archive_days: int = DEFAULT_ARCHIVE_DAYS,
    now: float | None = None,
    git_bin: str = "git",
    dry_run: bool = False,
) -> list[str]:
    """Archive tracked skills unused for > archive_days into .archive/ in a separate commit."""
    now_ts = time.time() if now is None else now
    cutoff_seconds = archive_days * 86400
    archived_rels: list[str] = []

    for skill_dir in _discover_skill_dirs(repo):
        rel_dir = skill_dir.relative_to(repo).as_posix()
        if any(p == rel_dir or p.startswith(rel_dir + "/") for p in dirty_paths):
            continue

        last_used = _skill_last_used_epoch(repo, skill_dir, git_bin=git_bin)
        if last_used <= 0.0 or (now_ts - last_used) <= cutoff_seconds:
            continue

        dest = _unique_archive_dest(repo, rel_dir, now_ts)
        dest_rel = dest.relative_to(repo).as_posix()
        if dry_run:
            print(f"[dry-run] would archive: {rel_dir} -> {dest_rel}")
            archived_rels.append(rel_dir)
            continue

        dest.parent.mkdir(parents=True, exist_ok=True)
        run_git(repo, ["mv", rel_dir, dest_rel], git_bin=git_bin)
        _prune_empty_parents(skill_dir.parent, repo)
        archived_rels.append(rel_dir)

    if archived_rels and not dry_run:
        summary = ", ".join(archived_rels)
        msg = f"archive: move unused skills (>{archive_days}d) to {ARCHIVE_DIR_NAME}/: {summary}"
        if len(msg) > 120:
            msg = msg[:117] + "..."
        id_args = _git_identity_args(repo, git_bin=git_bin)
        run_git(repo, [*id_args, "commit", "-m", msg], git_bin=git_bin)

    return archived_rels


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Lint dirty skills-mutable files, snapshot commits, and archive stale skills."
    )
    parser.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    parser.add_argument("--max-lines", type=int, default=DEFAULT_MAX_LINES)
    parser.add_argument("--archive-days", type=int, default=DEFAULT_ARCHIVE_DAYS)
    parser.add_argument("--lint-all", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--git-bin", default="git")
    parser.add_argument("--check-prefix", action="append", dest="check_prefixes")
    parser.add_argument("--skip-path-check", action="store_true")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None, *, now: float | None = None) -> int:
    args = parse_args(argv)
    repo: Path = args.repo
    now_ts = time.time() if now is None else now
    prefixes = tuple(args.check_prefixes) if args.check_prefixes else CHECKABLE_PATH_PREFIXES

    if not (repo / ".git").is_dir():
        print(f"ERROR: skills-mutable git repository missing at {repo}", file=sys.stderr)
        return 1

    with contextlib.ExitStack() as stack:
        if not args.dry_run:
            lock_path = repo / ".git" / "hermes-state-snapshot.lock"
            lock_file = stack.enter_context(lock_path.open("a+", encoding="utf-8"))
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)

        try:
            dirty_all, lint_candidates = get_changed_files(repo, git_bin=args.git_bin)
        except subprocess.CalledProcessError as exc:
            err = exc.stderr.strip() or str(exc)
            print(f"ERROR: git status failed in {repo}: {err}", file=sys.stderr)
            return 1

        to_lint = collect_all_lint_files(repo) if args.lint_all else lint_candidates
        violations: list[Violation] = []
        for fpath in to_lint:
            rel_path = fpath.relative_to(repo).as_posix()
            violations.extend(
                lint_file(
                    fpath,
                    rel_path,
                    max_lines=args.max_lines,
                    checkable_prefixes=prefixes,
                    skip_path_check=args.skip_path_check,
                )
            )

        if violations:
            for v in violations:
                print(v.format(), file=sys.stderr)
            print(
                f"SKILLS_LINT_FAIL: {len(violations)} violation(s) found; aborting snapshot commit.",
                file=sys.stderr,
            )
            return 1

        try:
            committed = commit_snapshot(
                repo,
                dirty_all,
                now=now_ts,
                git_bin=args.git_bin,
                dry_run=args.dry_run,
            )
            # Re-read dirty set as empty after commit (or preserve dirty_all on dry-run).
            remaining_dirty: Sequence[str] = dirty_all if args.dry_run else ()
            archived = archive_stale_skills(
                repo,
                dirty_paths=remaining_dirty,
                archive_days=args.archive_days,
                now=now_ts,
                git_bin=args.git_bin,
                dry_run=args.dry_run,
            )
        except subprocess.CalledProcessError as exc:
            err = exc.stderr.strip() or str(exc)
            print(f"ERROR: git operation failed in {repo}: {err}", file=sys.stderr)
            return 1

        committed_flag = 1 if committed else 0
        if committed_flag == 0 and not archived:
            print("SKILLS_SNAPSHOT_OK: no changes")
        else:
            print(f"SKILLS_SNAPSHOT_OK: committed={committed_flag} archived={len(archived)}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
