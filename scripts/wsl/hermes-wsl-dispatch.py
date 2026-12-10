#!/usr/bin/env python3
"""Fail-closed SSH ForceCommand dispatcher for the restricted WSL2 hermes-runner user.

Installed at /usr/local/bin/hermes-wsl-dispatch (0755 root:root) and enforced via
both /home/hermes-runner/.ssh/authorized_keys (command=...,restrict) and
/etc/ssh/sshd_config.d/90-hermes-runner.conf (Match User hermes-runner).

Every command is dispatched via subprocess.run(..., shell=False) against an explicit
subcommand allowlist rooted in REPO_ROOT. Arbitrary shell execution, path traversal,
shell metacharacters, credential paths, main/master writes, and self-modification of
scripts/wsl/ are rejected fail-closed (exit 126).
"""

from __future__ import annotations

import importlib.util
import os
import re
import shlex
import subprocess  # noqa: S404
import sys
from pathlib import Path
from typing import Any

DEFAULT_REPO_ROOT = Path("/home/hermes-runner/pi-nixos")
EXIT_REJECTED = 126

FORBIDDEN_SHELL_CHARS = frozenset(";|&$`><\n\r")

BRANCH_RE = re.compile(
    r"^(feat|fix|docs|refactor|test|chore|security)/[a-z0-9][a-z0-9._-]{0,79}$"
)
PROTECTED_BRANCHES = frozenset({"main", "master"})

PROTECTED_PATCH_PREFIXES = (
    "secrets/",
    ".git/",
    ".github/",
    ".githooks/",
    "scripts/wsl/",
)
PROTECTED_PATCH_FILES = frozenset(
    {
        ".sops.yaml",
        "scripts/review-diff.sh",
        "scripts/check.sh",
        "flake.nix",
        "flake.lock",
    }
)
READ_DENIED_PREFIXES = ("secrets/", ".git/")
READ_DENIED_SUFFIXES = (".age", ".key", ".pem")
MAX_READ_LINES = 2000
MAX_PR_NUMBER = 999_999


class DispatchRejectedError(Exception):
    """Raised when an incoming SSH_ORIGINAL_COMMAND violates the allowlist."""


def _repo_root() -> Path:
    return Path(os.environ.get("HERMES_RUNNER_REPO", str(DEFAULT_REPO_ROOT))).resolve()


def _reject_shell_metachars(raw: str) -> None:
    for ch in raw:
        if ch in FORBIDDEN_SHELL_CHARS:
            raise DispatchRejectedError(f"forbidden shell metacharacter: {ch!r}")


def _resolve_repo_relpath(repo_root: Path, rel: str) -> Path:
    if not rel or rel.startswith(("/", "~")):
        raise DispatchRejectedError(f"absolute or home-relative path denied: {rel}")
    candidate = (repo_root / rel).resolve()
    try:
        candidate.relative_to(repo_root)
    except ValueError as exc:
        raise DispatchRejectedError(f"path escapes repo root: {rel}") from exc
    return candidate


def _validate_read_relpath(repo_root: Path, rel: str) -> str:
    resolved = _resolve_repo_relpath(repo_root, rel)
    resolved_rel = resolved.relative_to(repo_root).as_posix()
    raw_norm = rel.replace("\\", "/").lstrip("./")
    for candidate in (raw_norm, resolved_rel):
        if any(candidate.startswith(prefix) for prefix in READ_DENIED_PREFIXES):
            raise DispatchRejectedError(f"protected read path denied: {rel}")
        name = Path(candidate).name
        if (
            name == ".env"
            or name.startswith(".env.")
            or any(name.endswith(suffix) for suffix in READ_DENIED_SUFFIXES)
        ):
            raise DispatchRejectedError(f"sensitive read target denied: {rel}")
    if resolved.exists() and not resolved.is_file():
        raise DispatchRejectedError(f"read-file target is not a regular file: {rel}")
    return resolved_rel


def _validate_branch_name(branch: str) -> str:
    if branch in PROTECTED_BRANCHES:
        raise DispatchRejectedError(f"protected branch denied: {branch}")
    if not BRANCH_RE.fullmatch(branch):
        raise DispatchRejectedError(
            f"branch name must match {BRANCH_RE.pattern}: {branch}"
        )
    return branch


def _extract_patch_paths(patch_text: str) -> list[str]:
    paths: list[str] = []
    for line in patch_text.splitlines():
        if line.startswith(("+++ ", "--- ")):
            target = line[4:].split("\t", 1)[0].strip()
            if target == "/dev/null":
                continue
            if target.startswith(("a/", "b/")):
                target = target[2:]
            paths.append(target)
        elif line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                for p in (parts[2], parts[3]):
                    paths.append(p[2:] if p.startswith(("a/", "b/")) else p)
    return paths


def validate_patch_content(repo_root: Path, patch_text: str) -> list[str]:
    """Validate that a unified diff only touches allowed repo-relative paths."""
    if not patch_text.strip():
        raise DispatchRejectedError("empty patch rejected")
    paths = _extract_patch_paths(patch_text)
    if not paths:
        raise DispatchRejectedError("no target file headers found in patch")
    for raw_path in paths:
        norm = raw_path.strip()
        if norm.startswith("/") or ".." in Path(norm).parts:
            raise DispatchRejectedError(f"unsafe patch path denied: {norm}")
        if norm in PROTECTED_PATCH_FILES or any(
            norm.startswith(prefix) for prefix in PROTECTED_PATCH_PREFIXES
        ):
            raise DispatchRejectedError(f"protected patch target denied: {norm}")
        _resolve_repo_relpath(repo_root, norm)
    corruption = _load_redactor_gate().scan_diff_for_redactor_corruption(patch_text)
    if corruption:
        raise DispatchRejectedError(
            "redactor/truncation corruption detected: " + "; ".join(corruption[:5])
        )
    return sorted(set(paths))


def _load_redactor_gate() -> Any:
    gate_path = Path(__file__).resolve().parent / "redactor_gate.py"
    if not gate_path.is_file():
        raise DispatchRejectedError(f"missing redactor gate module: {gate_path}")
    spec = importlib.util.spec_from_file_location("redactor_gate", gate_path)
    if spec is None or spec.loader is None:
        raise DispatchRejectedError(f"unable to load redactor gate module: {gate_path}")
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as exc:
        raise DispatchRejectedError(f"failed to load redactor gate module: {exc}") from exc
    return mod


def build_command(
    raw_command: str,
    repo_root: Path,
    *,
    current_branch: str | None = None,
) -> tuple[list[str], bool]:
    """Parse SSH_ORIGINAL_COMMAND and return (argv, pass_stdin) or raise DispatchRejectedError."""
    if not raw_command or not raw_command.strip():
        raise DispatchRejectedError("empty command denied (interactive shell disabled)")

    _reject_shell_metachars(raw_command)

    try:
        tokens = shlex.split(raw_command)
    except ValueError as exc:
        raise DispatchRejectedError(f"invalid quoting: {exc}") from exc

    if not tokens:
        raise DispatchRejectedError("empty command denied")

    verb, args = tokens[0], tokens[1:]

    if verb == "status":
        if args:
            raise DispatchRejectedError("status takes no arguments")
        return (["git", "status", "--short", "--branch"], False)

    if verb == "check":
        if args == []:
            return (["nix", "develop", "--command", "./scripts/check.sh"], False)
        if args == ["--skip-nix-eval"]:
            return (["env", "SKIP_NIX_EVAL=1", "./scripts/check.sh"], False)
        raise DispatchRejectedError(f"unsupported check args: {args}")

    if verb == "pytest":
        if not args:
            return (["nix", "develop", "--command", "pytest", "-q", "tests"], False)
        if len(args) != 1:
            raise DispatchRejectedError("pytest accepts at most one repo-relative path")
        resolved = _resolve_repo_relpath(repo_root, args[0])
        rel = str(resolved.relative_to(repo_root))
        return (["nix", "develop", "--command", "pytest", "-q", rel], False)

    if verb == "py-compile":
        if not args:
            raise DispatchRejectedError("py-compile requires at least one repo-relative .py path")
        rels: list[str] = []
        for item in args:
            resolved = _resolve_repo_relpath(repo_root, item)
            if resolved.suffix != ".py":
                raise DispatchRejectedError(f"py-compile only allows .py files: {item}")
            rels.append(str(resolved.relative_to(repo_root)))
        return (["python3", "-m", "py_compile", *rels], False)

    if verb == "git-sync":
        if args:
            raise DispatchRejectedError("git-sync takes no arguments")
        return (["git", "fetch", "origin", "main"], False)

    if verb == "git-branch":
        if len(args) != 1:
            raise DispatchRejectedError("git-branch requires exactly one branch name")
        branch = _validate_branch_name(args[0])
        return (["git", "checkout", "-B", branch, "origin/main"], False)

    if verb == "git-diff":
        if args == []:
            return (["git", "diff"], False)
        if args == ["--cached"]:
            return (["git", "diff", "--cached"], False)
        raise DispatchRejectedError(f"unsupported git-diff args: {args}")

    if verb == "git-log":
        count = "10"
        if len(args) == 1:
            if not args[0].isdigit() or not (1 <= int(args[0]) <= 50):
                raise DispatchRejectedError("git-log count must be 1..50")
            count = args[0]
        elif args:
            raise DispatchRejectedError("git-log accepts at most one numeric count")
        return (["git", "log", f"-n{count}", "--oneline"], False)

    if verb == "read-file":
        if len(args) not in (1, 3):
            raise DispatchRejectedError("read-file requires <relpath> or <relpath> <start> <end>")
        rel = _validate_read_relpath(repo_root, args[0])
        if len(args) == 1:
            return (["cat", "--", rel], False)
        start_s, end_s = args[1], args[2]
        if not (start_s.isdigit() and end_s.isdigit()):
            raise DispatchRejectedError("read-file line range must be positive integers")
        start, end = int(start_s), int(end_s)
        if start < 1 or end < start:
            raise DispatchRejectedError("read-file requires 1 <= start <= end")
        if (end - start + 1) > MAX_READ_LINES:
            raise DispatchRejectedError(f"read-file range exceeds {MAX_READ_LINES} lines")
        return (["sed", "-n", f"{start},{end}p", "--", rel], False)

    if verb == "apply-patch":
        if args:
            raise DispatchRejectedError("apply-patch reads unified diff from stdin; takes no args")
        return (["git", "apply", "--index", "--whitespace=nowarn", "-"], True)

    if verb == "git-commit":
        if current_branch in PROTECTED_BRANCHES:
            raise DispatchRejectedError(f"cannot commit directly on protected branch: {current_branch}")
        if args == ["--stdin"]:
            return (["git", "commit", "-F", "-"], True)
        if len(args) != 1 or not args[0].strip():
            raise DispatchRejectedError("git-commit requires one non-empty message or --stdin")
        return (["git", "commit", "-m", args[0]], False)

    if verb == "git-push":
        if args:
            raise DispatchRejectedError("git-push takes no arguments (pushes current feature branch)")
        if not current_branch or current_branch in PROTECTED_BRANCHES:
            raise DispatchRejectedError(f"cannot push protected or detached branch: {current_branch!r}")
        _validate_branch_name(current_branch)
        return (["git", "push", "-u", "origin", current_branch], False)

    if verb == "pr-draft":
        if len(args) != 1 or not args[0].strip():
            raise DispatchRejectedError("pr-draft requires exactly one PR title (body on stdin)")
        if not current_branch or current_branch in PROTECTED_BRANCHES:
            raise DispatchRejectedError(f"cannot open PR from protected branch: {current_branch!r}")
        return (["gh", "pr", "create", "--draft", "--title", args[0], "--body-file", "-"], True)

    if verb in ("pr-checks", "pr-comments"):
        if len(args) > 1:
            raise DispatchRejectedError(f"{verb} accepts at most one numeric PR number")
        pr_args: list[str] = []
        if len(args) == 1:
            if not args[0].isdigit() or not (1 <= int(args[0]) <= MAX_PR_NUMBER):
                raise DispatchRejectedError(f"{verb} PR number must be 1..{MAX_PR_NUMBER}")
            pr_args = [args[0]]
        elif not current_branch or current_branch in PROTECTED_BRANCHES:
            raise DispatchRejectedError(
                f"{verb} without PR number requires a feature branch (got {current_branch!r})"
            )
        if verb == "pr-checks":
            return (["gh", "pr", "checks", *pr_args], False)
        return (["gh", "pr", "view", *pr_args, "--json", "title,state,url,comments,reviews"], False)

    raise DispatchRejectedError(f"command not in allowlist: {verb}")


def _get_current_branch(repo_root: Path) -> str | None:
    proc = subprocess.run(  # noqa: S603
        ["git", "symbolic-ref", "--short", "HEAD"],  # noqa: S607
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def main(argv: list[str] | None = None) -> int:
    _ = argv
    repo_root = _repo_root()
    raw_command = os.environ.get("SSH_ORIGINAL_COMMAND", "")

    current_branch = _get_current_branch(repo_root) if repo_root.is_dir() else None
    try:
        cmd, needs_stdin = build_command(
            raw_command, repo_root, current_branch=current_branch
        )
    except DispatchRejectedError as exc:
        print(f"hermes-wsl-dispatch: REJECTED: {exc}", file=sys.stderr)
        return EXIT_REJECTED

    stdin_payload: str | None = None
    if needs_stdin:
        stdin_payload = sys.stdin.read()
        if cmd[:2] == ["git", "apply"]:
            try:
                validate_patch_content(repo_root, stdin_payload)
            except DispatchRejectedError as exc:
                print(f"hermes-wsl-dispatch: REJECTED: {exc}", file=sys.stderr)
                return EXIT_REJECTED
        elif cmd[:3] == ["git", "commit", "-F"] and not stdin_payload.strip():
            print("hermes-wsl-dispatch: REJECTED: empty commit message on stdin", file=sys.stderr)
            return EXIT_REJECTED

    proc = subprocess.run(  # noqa: S603
        cmd,
        cwd=repo_root,
        input=stdin_payload,
        text=needs_stdin,
        check=False,
    )
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
