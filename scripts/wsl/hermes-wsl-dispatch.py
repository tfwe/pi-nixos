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

import contextlib
import datetime as dt
import fcntl
import importlib.util
import json
import os
import posixpath
import re
import secrets
import shlex
import signal
import subprocess  # noqa: S404
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

DEFAULT_REPO_ROOT = Path("/home/hermes-runner/pi-nixos")
DEFAULT_STAGED_CODER_BIN = Path("/usr/local/bin/staged-coder")
EXIT_REJECTED = 126

FORBIDDEN_SHELL_CHARS = frozenset(";|&$`><\n\r")

BRANCH_RE = re.compile(
    r"^(feat|fix|docs|refactor|test|chore|security)/[a-z0-9][a-z0-9._-]{0,79}$"
)
JOB_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[a-f0-9]{8}$")
REPO_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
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
        "scripts/review_diff.py",
        "scripts/check.sh",
        "flake.nix",
        "flake.lock",
    }
)
MUTATING_GIT_VERBS = frozenset(
    {"git-sync", "git-branch", "apply-patch", "git-commit", "git-push"}
)
_DISALLOWED_PATCH_MODE_RE = re.compile(
    r"^(?:(?:new|old)(?: file)? mode (?:120000|160000)\b"
    r"|index [0-9a-f]+\.\.[0-9a-f]+ (?:120000|160000)\b)"
)
_GIT_C_ESCAPES: dict[str, bytes] = {
    '"': b'"',
    "\\": b"\\",
    "a": b"\a",
    "b": b"\b",
    "f": b"\f",
    "n": b"\n",
    "r": b"\r",
    "t": b"\t",
    "v": b"\v",
}
READ_DENIED_PREFIXES = ("secrets/", ".git/")
READ_DENIED_SUFFIXES = (".age", ".key", ".pem")
MAX_READ_LINES = 2000
MAX_PR_NUMBER = 999_999
MAX_RUN_ID = 99_999_999_999_999
MAX_RUN_LOG_LINES = 120
MAX_PROMPT_BYTES = 32_768
MAX_LOG_LINES = 200
DEFAULT_LOG_LINES = 50


class DispatchRejectedError(Exception):
    """Raised when an incoming SSH_ORIGINAL_COMMAND violates the allowlist."""


def _repo_root() -> Path:
    return Path(os.environ.get("HERMES_RUNNER_REPO", str(DEFAULT_REPO_ROOT))).resolve()


def _staged_coder_bin() -> Path:
    return Path(os.environ.get("HERMES_STAGED_CODER_BIN", str(DEFAULT_STAGED_CODER_BIN)))


def _staged_state_root() -> Path:
    default = Path.home() / ".local" / "state" / "staged-coder"
    return Path(os.environ.get("HERMES_STAGED_STATE_DIR", str(default))).resolve()


DEFAULT_STAGED_ENV_FILE = Path("/etc/hermes-runner/staged-coder.env")


def _read_host_staged_repos_env() -> str:
    env_path = Path(
        os.environ.get("STAGED_CODER_ENV_FILE", str(DEFAULT_STAGED_ENV_FILE))
    )
    try:
        raw = env_path.read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].strip()
        if not stripped.startswith("HERMES_STAGED_REPOS="):
            continue
        val_raw = stripped.split("=", 1)[1].strip()
        if not val_raw:
            return ""
        try:
            tokens = shlex.split(val_raw, comments=True)
        except ValueError:
            return ""
        return tokens[0].strip() if tokens else ""
    return ""


def _allowed_staged_repos(repo_root: Path) -> dict[str, Path]:
    repos: dict[str, Path] = {"pi-nixos": repo_root.resolve()}
    extra = os.environ.get("HERMES_STAGED_REPOS", "").strip()
    if not extra:
        extra = _read_host_staged_repos_env()
    if extra:
        for entry in extra.split(","):
            entry = entry.strip()
            if not entry or "=" not in entry:
                continue
            name, path_s = entry.split("=", 1)
            name = name.strip()
            if REPO_NAME_RE.fullmatch(name) and path_s.strip():
                repos[name] = Path(path_s.strip()).resolve()
    return repos


def resolve_staged_repo(repo_root: Path, repo_name: str) -> Path:
    if not REPO_NAME_RE.fullmatch(repo_name):
        raise DispatchRejectedError(f"invalid repo name: {repo_name}")
    allowed = _allowed_staged_repos(repo_root)
    if repo_name not in allowed:
        raise DispatchRejectedError(
            f"repo not in staged-run allowlist: {repo_name} (allowed: {', '.join(sorted(allowed))})"
        )
    return allowed[repo_name]


def _validate_job_id(job_id: str) -> str:
    if not JOB_ID_RE.fullmatch(job_id):
        raise DispatchRejectedError(f"invalid job_id format: {job_id}")
    return job_id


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


def _unquote_git_path(raw: str) -> str:
    if raw.startswith('"') or raw.endswith('"'):
        if len(raw) < 2 or not (raw.startswith('"') and raw.endswith('"')):
            raise DispatchRejectedError(f"malformed quoted patch path: {raw}")
        inner = raw[1:-1]
        buf = bytearray()
        idx = 0
        while idx < len(inner):
            ch = inner[idx]
            if ch != "\\":
                buf.extend(ch.encode("utf-8"))
                idx += 1
                continue
            idx += 1
            if idx >= len(inner):
                raise DispatchRejectedError(f"truncated escape in patch path: {raw}")
            esc = inner[idx]
            if esc in _GIT_C_ESCAPES:
                buf.extend(_GIT_C_ESCAPES[esc])
                idx += 1
            elif (
                esc in "01234567"
                and idx + 2 < len(inner)
                and all(c in "01234567" for c in inner[idx : idx + 3])
            ):
                val = int(inner[idx : idx + 3], 8)
                if val > 255:
                    raise DispatchRejectedError(f"invalid octal escape in patch path: {raw}")
                buf.append(val)
                idx += 3
            else:
                raise DispatchRejectedError(f"unsupported escape in patch path: {raw}")
        try:
            decoded = buf.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DispatchRejectedError(f"invalid UTF-8 in quoted patch path: {raw}") from exc
    else:
        decoded = raw

    if any(bad in decoded for bad in ("\x00", "\n", "\r", "\\")):
        raise DispatchRejectedError(f"forbidden control or backslash char in patch path: {raw}")
    return decoded


def _parse_diff_git_tokens(line: str) -> tuple[str, str]:
    rest = line[len("diff --git ") :].strip()
    tokens: list[str] = []
    idx = 0
    n = len(rest)
    while idx < n and len(tokens) < 2:
        while idx < n and rest[idx] == " ":
            idx += 1
        if idx >= n:
            break
        if rest[idx] == '"':
            start = idx
            idx += 1
            closed = False
            while idx < n:
                if rest[idx] == "\\":
                    idx += 2
                    continue
                if rest[idx] == '"':
                    idx += 1
                    closed = True
                    break
                idx += 1
            if not closed:
                raise DispatchRejectedError(f"unclosed quoted token in diff --git header: {line}")
            tokens.append(rest[start:idx])
        else:
            start = idx
            while idx < n and rest[idx] != " ":
                idx += 1
            tokens.append(rest[start:idx])
    if len(tokens) != 2:
        raise DispatchRejectedError(f"malformed diff --git header: {line}")
    return (tokens[0], tokens[1])


def _extract_patch_paths(patch_text: str) -> list[str]:
    paths: list[str] = []

    def _add_header_path(raw_token: str) -> None:
        decoded = _unquote_git_path(raw_token)
        if decoded == "/dev/null":
            return
        if decoded.startswith(("a/", "b/")):
            paths.append(decoded[2:])
        else:
            paths.append(decoded)
            if "/" in decoded:
                paths.append(decoded.split("/", 1)[1])

    for line in patch_text.splitlines():
        if line.startswith(("+++ ", "--- ")):
            target = line[4:].split("\t", 1)[0].strip()
            if target == "/dev/null":
                continue
            _add_header_path(target)
        elif line.startswith("diff --git "):
            src, dst = _parse_diff_git_tokens(line)
            _add_header_path(src)
            _add_header_path(dst)
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            for prefix in ("rename from ", "rename to ", "copy from ", "copy to "):
                if line.startswith(prefix):
                    raw_target = line[len(prefix) :].strip()
                    paths.append(_unquote_git_path(raw_target))
                    break
    return paths


def validate_patch_content(repo_root: Path, patch_text: str) -> list[str]:
    """Validate that a unified diff only touches allowed repo-relative paths."""
    if not patch_text.strip():
        raise DispatchRejectedError("empty patch rejected")
    for line in patch_text.splitlines():
        if _DISALLOWED_PATCH_MODE_RE.match(line):
            raise DispatchRejectedError(f"symlink/gitlink mode rejected in patch: {line}")
        if line.startswith(("GIT binary patch", "Binary files ")):
            raise DispatchRejectedError(f"binary patch rejected: {line}")
    paths = _extract_patch_paths(patch_text)
    if not paths:
        raise DispatchRejectedError("no target file headers found in patch")
    canonical_paths: list[str] = []
    for raw_path in paths:
        norm = raw_path.strip()
        if (
            not norm
            or norm.startswith("/")
            or "\\" in norm
            or "\x00" in norm
            or "\n" in norm
            or "\r" in norm
            or ".." in norm.split("/")
        ):
            raise DispatchRejectedError(f"unsafe patch path denied: {raw_path}")
        canonical = posixpath.normpath(norm)
        if (
            not canonical
            or canonical == "."
            or canonical.startswith("/")
            or ".." in canonical.split("/")
        ):
            raise DispatchRejectedError(f"unsafe patch path denied: {raw_path}")
        resolved = _resolve_repo_relpath(repo_root, canonical)
        resolved_rel = resolved.relative_to(repo_root).as_posix()
        for candidate in (canonical, resolved_rel):
            if candidate in PROTECTED_PATCH_FILES or any(
                candidate.startswith(prefix) for prefix in PROTECTED_PATCH_PREFIXES
            ):
                raise DispatchRejectedError(f"protected patch target denied: {candidate}")
        canonical_paths.append(canonical)
    corruption = _load_redactor_gate().scan_diff_for_redactor_corruption(patch_text)
    if corruption:
        raise DispatchRejectedError(
            "redactor/truncation corruption detected: " + "; ".join(corruption[:5])
        )
    return sorted(set(canonical_paths))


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


def _parse_staged_run_args(args: list[str], repo_root: Path) -> list[str]:
    repo_name = "pi-nixos"
    issue_num = ""
    idx = 0
    while idx < len(args) and args[idx].startswith("--"):
        flag = args[idx]
        if flag == "--repo":
            if idx + 1 >= len(args):
                raise DispatchRejectedError("staged-run --repo requires a repo name")
            repo_name = args[idx + 1]
            idx += 2
        elif flag == "--issue":
            if idx + 1 >= len(args):
                raise DispatchRejectedError("staged-run --issue requires a numeric issue id")
            issue_val = args[idx + 1]
            if not issue_val.isdigit() or not (1 <= int(issue_val) <= MAX_PR_NUMBER):
                raise DispatchRejectedError(f"staged-run --issue must be 1..{MAX_PR_NUMBER}")
            issue_num = issue_val
            idx += 2
        else:
            raise DispatchRejectedError(f"unsupported staged-run flag: {flag}")
    positional = args[idx:]
    if len(positional) != 2:
        raise DispatchRejectedError(
            "staged-run requires [--repo <name>] [--issue <num>] <branch> <pr-title> (prompt on stdin)"
        )
    branch_raw, title = positional[0], positional[1]
    resolve_staged_repo(repo_root, repo_name)
    branch = _validate_branch_name(branch_raw)
    if not title.strip() or len(title) > 200:
        raise DispatchRejectedError("staged-run requires a non-empty PR title (<= 200 chars)")
    return ["__staged_run__", repo_name, issue_num, branch, title]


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
        if args[0].startswith("-"):
            raise DispatchRejectedError(f"leading-dash pytest argument denied: {args[0]}")
        resolved = _resolve_repo_relpath(repo_root, args[0])
        rel = str(resolved.relative_to(repo_root))
        if rel.startswith("-"):
            raise DispatchRejectedError(f"leading-dash pytest path denied: {rel}")
        return (["nix", "develop", "--command", "pytest", "-q", "--", rel], False)

    if verb == "py-compile":
        if not args:
            raise DispatchRejectedError("py-compile requires at least one repo-relative .py path")
        rels = []
        for item in args:
            if item.startswith("-"):
                raise DispatchRejectedError(f"leading-dash py-compile argument denied: {item}")
            resolved = _resolve_repo_relpath(repo_root, item)
            if resolved.suffix != ".py":
                raise DispatchRejectedError(f"py-compile only allows .py files: {item}")
            rel = str(resolved.relative_to(repo_root))
            if rel.startswith("-"):
                raise DispatchRejectedError(f"leading-dash py-compile path denied: {rel}")
            rels.append(rel)
        return (["python3", "-m", "py_compile", "--", *rels], False)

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
        return (["git", "apply", "-p1", "--index", "--whitespace=nowarn", "-"], True)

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
        return (
            [
                "gh",
                "pr",
                "view",
                *pr_args,
                "--json",
                "title,state,isDraft,mergeable,mergeStateStatus,headRefName,headRefOid,url,comments,reviews",
            ],
            False,
        )

    if verb == "issue-list":
        if args:
            raise DispatchRejectedError("issue-list takes no arguments")
        return (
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
            False,
        )

    if verb == "issue-view":
        if len(args) != 1 or not args[0].isdigit() or not (1 <= int(args[0]) <= MAX_PR_NUMBER):
            raise DispatchRejectedError(f"issue-view requires one numeric issue id (1..{MAX_PR_NUMBER})")
        return (
            [
                "gh",
                "issue",
                "view",
                args[0],
                "--json",
                "number,title,state,body,labels,milestone,comments",
            ],
            False,
        )

    if verb == "pr-list":
        if args:
            raise DispatchRejectedError("pr-list takes no arguments")
        return (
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
            False,
        )

    if verb == "pr-run-log":
        if len(args) != 1 or not args[0].isdigit() or not (1 <= int(args[0]) <= MAX_RUN_ID):
            raise DispatchRejectedError(f"pr-run-log requires one numeric run id (1..{MAX_RUN_ID})")
        return (["__pr_run_log__", args[0]], False)

    if verb == "git-clean":
        if args:
            raise DispatchRejectedError("git-clean takes no arguments")
        return (["__git_clean__"], False)

    if verb == "staged-run":
        return (_parse_staged_run_args(args, repo_root), True)

    if verb == "staged-status":
        if len(args) > 1:
            raise DispatchRejectedError("staged-status accepts at most one job_id")
        job_id = _validate_job_id(args[0]) if args else ""
        return (["__staged_status__", job_id], False)

    if verb == "staged-logs":
        if len(args) > 2:
            raise DispatchRejectedError("staged-logs accepts [<job_id>] [<lines>]")
        job_id = ""
        lines = DEFAULT_LOG_LINES
        if len(args) == 1:
            if args[0].isdigit():
                lines = int(args[0])
            else:
                job_id = _validate_job_id(args[0])
        elif len(args) == 2:
            job_id = _validate_job_id(args[0])
            if not args[1].isdigit():
                raise DispatchRejectedError("staged-logs line count must be a positive integer")
            lines = int(args[1])
        if not (1 <= lines <= MAX_LOG_LINES):
            raise DispatchRejectedError(f"staged-logs lines must be 1..{MAX_LOG_LINES}")
        return (["__staged_logs__", job_id, str(lines)], False)

    if verb == "staged-cancel":
        if len(args) != 1:
            raise DispatchRejectedError("staged-cancel requires exactly one job_id")
        return (["__staged_cancel__", _validate_job_id(args[0])], False)

    raise DispatchRejectedError(f"command not in allowlist: {verb}")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _resolve_job_dir(state_root: Path, job_id: str) -> tuple[str, Path]:
    if not job_id:
        latest_file = state_root / "latest"
        if not latest_file.is_file():
            raise DispatchRejectedError("no staged-coder jobs found")
        job_id = _validate_job_id(latest_file.read_text(encoding="utf-8").strip())
    else:
        job_id = _validate_job_id(job_id)
    jobs_root = (state_root / "jobs").resolve()
    job_dir = (jobs_root / job_id).resolve()
    try:
        job_dir.relative_to(jobs_root)
    except ValueError as exc:
        raise DispatchRejectedError(f"job path escapes state root: {job_id}") from exc
    if not job_dir.is_dir():
        raise DispatchRejectedError(f"unknown job_id: {job_id}")
    return (job_id, job_dir)


def _read_optional_text(path: Path) -> str:
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="replace").strip()


def start_staged_job(
    repo_root: Path,
    repo_name: str,
    issue_num: str,
    branch: str,
    title: str,
    prompt_text: str,
    *,
    state_root: Path | None = None,
    coder_bin: Path | None = None,
) -> dict[str, Any]:
    """Validate prompt, enforce single-flight lock, and spawn staged-coder detached."""
    if not prompt_text.strip():
        raise DispatchRejectedError("staged-run requires a non-empty task prompt on stdin")
    if len(prompt_text.encode("utf-8")) > MAX_PROMPT_BYTES:
        raise DispatchRejectedError(f"staged-run prompt exceeds {MAX_PROMPT_BYTES} bytes")

    target_repo = resolve_staged_repo(repo_root, repo_name)
    branch = _validate_branch_name(branch)
    bin_path = coder_bin if coder_bin is not None else _staged_coder_bin()
    if not bin_path.is_file() or not os.access(bin_path, os.X_OK):
        raise DispatchRejectedError(f"staged-coder binary not executable: {bin_path}")

    root = (state_root if state_root is not None else _staged_state_root()).resolve()
    jobs_dir = root / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    lock_path = root / f"active-{repo_name}.lock"
    active_meta_path = root / f"active-{repo_name}.json"

    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        if active_meta_path.is_file():
            try:
                active = json.loads(active_meta_path.read_text(encoding="utf-8"))
            except ValueError:
                active = {}
            active_pid = int(active.get("pid", 0) or 0)
            active_id = str(active.get("job_id", ""))
            if active_id and _pid_alive(active_pid):
                active_exit = _read_optional_text(jobs_dir / active_id / "exit_code.txt")
                if not active_exit:
                    raise DispatchRejectedError(
                        f"staged-run already active for {repo_name}: job_id={active_id} (pid={active_pid})"
                    )

        now = dt.datetime.now(dt.UTC)
        job_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}"
        job_dir = jobs_dir / job_id
        job_dir.mkdir(mode=0o700, parents=True, exist_ok=False)

        prompt_path = job_dir / "prompt.md"
        prompt_path.write_text(prompt_text, encoding="utf-8")
        os.chmod(prompt_path, 0o600)

        log_path = job_dir / "run.log"
        cmd = [
            str(bin_path),
            "--repo",
            str(target_repo),
            "--flake-dir",
            str(repo_root.resolve()),
            "--branch",
            branch,
            "--title",
            title,
            "--prompt-file",
            str(prompt_path),
            "--state-dir",
            str(job_dir),
        ]
        if issue_num:
            cmd.extend(["--issue", issue_num])

        with log_path.open("wb") as log_fh:
            proc = subprocess.Popen(  # noqa: S603
                cmd,
                cwd=target_repo,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )

        meta: dict[str, Any] = {
            "job_id": job_id,
            "repo": repo_name,
            "branch": branch,
            "title": title,
            "issue": issue_num or None,
            "pid": proc.pid,
            "pgid": proc.pid,
            "started_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "state": "running",
        }
        (job_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        active_meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        (root / "latest").write_text(job_id + "\n", encoding="utf-8")
        return meta


_ATTEMPT_RE = re.compile(r"(?:\(|on )attempt (\d+)\b")
_ERROR_LINE_RE = re.compile(r"^(?:ERROR|WARNING|FAIL-CLOSED):")
_MAX_SUMMARY_BYTES = 262_144
_MAX_PLANNER_CHARS = 128
_SECRET_REDACT_RE = re.compile(
    r"(?:"
    r"gh[pousr]_[A-Za-z0-9_]{16,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|AGE-" r"SECRET-KEY-1[0-9A-Z]{20,}"
    r"|sk-[A-Za-z0-9_-]{16,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|(?i:bearer)\s+[A-Za-z0-9._~+/=-]{16,}"
    r")"
)


def _redact_secrets(text: str) -> str:
    return _SECRET_REDACT_RE.sub("[REDACTED]", text)


def _summarize_run_log(job_dir: Path, state: str) -> dict[str, Any]:
    log_path = job_dir / "run.log"
    if not log_path.is_file():
        return {
            "attempt": None,
            "log_idle_s": None,
            "tests_passed": None,
            "last_error_tail": None,
        }

    stat = log_path.stat()
    log_idle_s = max(0, int(dt.datetime.now(dt.UTC).timestamp() - stat.st_mtime))
    with log_path.open("rb") as fh:
        offset = max(0, stat.st_size - _MAX_SUMMARY_BYTES)
        if offset:
            fh.seek(offset)
        raw = fh.read(_MAX_SUMMARY_BYTES)
    lines = raw.decode("utf-8", errors="replace").splitlines()
    if offset and lines:
        lines = lines[1:]

    attempt: int | None = None
    tests_passed: bool | None = None
    last_err: str | None = None

    for line in lines:
        match = _ATTEMPT_RE.search(line)
        if match:
            attempt = int(match.group(1))
        if "Verification PASSED" in line:
            tests_passed = True
        elif "Verification FAILED" in line:
            tests_passed = False
        stripped = line.strip()
        if _ERROR_LINE_RE.match(stripped):
            last_err = stripped

    if last_err is None and state == "failed" and lines:
        last_err = _redact_secrets("\n".join(lines[-5:]))[-400:]
    elif last_err is not None:
        last_err = _redact_secrets(last_err)[:400]

    return {
        "attempt": attempt,
        "log_idle_s": log_idle_s,
        "tests_passed": tests_passed,
        "last_error_tail": last_err,
    }


def get_staged_status(job_id: str, *, state_root: Path | None = None) -> dict[str, Any]:
    root = (state_root if state_root is not None else _staged_state_root()).resolve()
    resolved_id, job_dir = _resolve_job_dir(root, job_id)
    meta_path = job_dir / "meta.json"
    if not meta_path.is_file():
        raise DispatchRejectedError(f"missing job metadata for {resolved_id}")
    meta: dict[str, Any] = json.loads(meta_path.read_text(encoding="utf-8"))

    exit_s = _read_optional_text(job_dir / "exit_code.txt")
    stage = _read_optional_text(job_dir / "stage.txt") or "starting"
    pr_url = _read_optional_text(job_dir / "pr_url.txt") or None
    finished_at = _read_optional_text(job_dir / "finished_at.txt") or None
    cancelled = (job_dir / "cancelled").is_file()
    pid = int(meta.get("pid", 0) or 0)

    exit_code: int | None = int(exit_s) if exit_s.lstrip("-").isdigit() else None
    if cancelled:
        state = "cancelled"
    elif exit_code is not None:
        state = "succeeded" if exit_code == 0 else "failed"
    elif _pid_alive(pid):
        state = "running"
    else:
        state = "failed"

    started_s = str(meta.get("started_at", ""))
    elapsed_s: int | None = None
    if started_s:
        try:
            start_dt = dt.datetime.strptime(started_s, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=dt.UTC
            )
            end_dt = (
                dt.datetime.strptime(finished_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)
                if finished_at
                else dt.datetime.now(dt.UTC)
            )
            elapsed_s = max(0, int((end_dt - start_dt).total_seconds()))
        except ValueError:
            elapsed_s = None

    planner_raw = _read_optional_text(job_dir / "planner.txt")
    planner_line = next((ln.strip() for ln in planner_raw.splitlines() if ln.strip()), "")
    planner = _redact_secrets(planner_line)[:_MAX_PLANNER_CHARS] or None
    summary = _summarize_run_log(job_dir, state)

    return {
        "job_id": resolved_id,
        "state": state,
        "stage": stage,
        "planner": planner,
        "attempt": summary["attempt"],
        "log_idle_s": summary["log_idle_s"],
        "tests_passed": summary["tests_passed"],
        "last_error_tail": summary["last_error_tail"],
        "repo": meta.get("repo"),
        "branch": meta.get("branch"),
        "title": meta.get("title"),
        "issue": meta.get("issue"),
        "started_at": started_s or None,
        "finished_at": finished_at,
        "elapsed_s": elapsed_s,
        "exit_code": exit_code,
        "pr_url": pr_url,
    }


def get_staged_logs(
    job_id: str, lines: int = DEFAULT_LOG_LINES, *, state_root: Path | None = None
) -> str:
    root = (state_root if state_root is not None else _staged_state_root()).resolve()
    _, job_dir = _resolve_job_dir(root, job_id)
    log_path = job_dir / "run.log"
    if not log_path.is_file():
        return ""
    all_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(all_lines[-lines:]) + ("\n" if all_lines else "")


def cancel_staged_job(job_id: str, *, state_root: Path | None = None) -> dict[str, Any]:
    root = (state_root if state_root is not None else _staged_state_root()).resolve()
    resolved_id, job_dir = _resolve_job_dir(root, job_id)
    meta_path = job_dir / "meta.json"
    if not meta_path.is_file():
        raise DispatchRejectedError(f"missing job metadata for {resolved_id}")
    meta: dict[str, Any] = json.loads(meta_path.read_text(encoding="utf-8"))
    pgid = int(meta.get("pgid", 0) or 0)
    signaled = False
    if pgid > 0 and _pid_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGTERM)
            signaled = True
        except ProcessLookupError:
            signaled = False
    (job_dir / "cancelled").write_text(
        dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ") + "\n", encoding="utf-8"
    )
    return {"job_id": resolved_id, "state": "cancelled", "signaled": signaled}


def get_pr_run_log(
    repo_root: Path, run_id: str, *, max_lines: int = MAX_RUN_LOG_LINES
) -> tuple[int, str, str]:
    if not run_id.isdigit() or not (1 <= int(run_id) <= MAX_RUN_ID):
        raise DispatchRejectedError(f"pr-run-log requires one numeric run id (1..{MAX_RUN_ID})")
    try:
        proc = subprocess.run(  # noqa: S603
            ["gh", "run", "view", run_id, "--log-failed"],  # noqa: S607
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return (124, "", "gh run view timed out after 30s\n")
    lines = proc.stdout.splitlines()
    tail = "\n".join(lines[-max_lines:]) + ("\n" if lines else "")
    err_lines = proc.stderr.splitlines()
    err_tail = "\n".join(err_lines[-max_lines:]) + ("\n" if err_lines else "")
    return (proc.returncode, tail, err_tail)


@contextlib.contextmanager
def _repo_mutation_lock(state_root: Path | None, verb: str) -> Iterator[None]:
    root = (state_root if state_root is not None else _staged_state_root()).resolve()
    jobs_dir = root / "jobs"
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / "active-pi-nixos.lock"
    active_meta_path = root / "active-pi-nixos.json"

    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise DispatchRejectedError(
                f"cannot {verb} while staged-run lock is held"
            ) from exc

        if active_meta_path.is_file():
            try:
                active = json.loads(active_meta_path.read_text(encoding="utf-8"))
            except ValueError:
                active = {}
            active_pid = int(active.get("pid", 0) or 0)
            active_id = str(active.get("job_id", ""))
            if active_id and _pid_alive(active_pid):
                active_exit = _read_optional_text(jobs_dir / active_id / "exit_code.txt")
                if not active_exit:
                    raise DispatchRejectedError(
                        f"cannot {verb} while staged-run is active: job_id={active_id} (pid={active_pid})"
                    )
        yield


def clean_repo_worktree(
    repo_root: Path, *, state_root: Path | None = None
) -> dict[str, Any]:
    with _repo_mutation_lock(state_root, "git-clean"):
        reset_proc = subprocess.run(  # noqa: S603
            ["git", "reset", "--hard", "HEAD"],  # noqa: S607
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if reset_proc.returncode != 0:
            raise DispatchRejectedError(
                f"git reset --hard HEAD failed: {reset_proc.stderr.strip() or reset_proc.stdout.strip()}"
            )
        clean_proc = subprocess.run(  # noqa: S603
            ["git", "clean", "-fd"],  # noqa: S607
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if clean_proc.returncode != 0:
            raise DispatchRejectedError(
                f"git clean -fd failed: {clean_proc.stderr.strip() or clean_proc.stdout.strip()}"
            )
    return {"cleaned": True, "branch": _get_current_branch(repo_root)}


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

    if cmd[0] == "__staged_run__":
        try:
            res = start_staged_job(
                repo_root,
                cmd[1],
                cmd[2],
                cmd[3],
                cmd[4],
                stdin_payload or "",
            )
        except DispatchRejectedError as exc:
            print(f"hermes-wsl-dispatch: REJECTED: {exc}", file=sys.stderr)
            return EXIT_REJECTED
        print(json.dumps(res, indent=2))
        return 0

    if cmd[0] == "__staged_status__":
        try:
            res = get_staged_status(cmd[1])
        except DispatchRejectedError as exc:
            print(f"hermes-wsl-dispatch: REJECTED: {exc}", file=sys.stderr)
            return EXIT_REJECTED
        print(json.dumps(res, indent=2))
        return 0

    if cmd[0] == "__staged_logs__":
        try:
            out = get_staged_logs(cmd[1], int(cmd[2]))
        except DispatchRejectedError as exc:
            print(f"hermes-wsl-dispatch: REJECTED: {exc}", file=sys.stderr)
            return EXIT_REJECTED
        sys.stdout.write(out)
        return 0

    if cmd[0] == "__staged_cancel__":
        try:
            res = cancel_staged_job(cmd[1])
        except DispatchRejectedError as exc:
            print(f"hermes-wsl-dispatch: REJECTED: {exc}", file=sys.stderr)
            return EXIT_REJECTED
        print(json.dumps(res, indent=2))
        return 0

    if cmd[0] == "__pr_run_log__":
        try:
            rc, out, err = get_pr_run_log(repo_root, cmd[1])
        except DispatchRejectedError as exc:
            print(f"hermes-wsl-dispatch: REJECTED: {exc}", file=sys.stderr)
            return EXIT_REJECTED
        if out:
            sys.stdout.write(out)
        if err:
            sys.stderr.write(err)
        return rc

    if cmd[0] == "__git_clean__":
        try:
            res = clean_repo_worktree(repo_root)
        except DispatchRejectedError as exc:
            print(f"hermes-wsl-dispatch: REJECTED: {exc}", file=sys.stderr)
            return EXIT_REJECTED
        print(json.dumps(res, indent=2))
        return 0

    verb = shlex.split(raw_command)[0]
    if verb in MUTATING_GIT_VERBS:
        try:
            with _repo_mutation_lock(None, verb):
                proc = subprocess.run(  # noqa: S603
                    cmd,
                    cwd=repo_root,
                    input=stdin_payload,
                    text=needs_stdin,
                    check=False,
                )
        except DispatchRejectedError as exc:
            print(f"hermes-wsl-dispatch: REJECTED: {exc}", file=sys.stderr)
            return EXIT_REJECTED
        return proc.returncode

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
