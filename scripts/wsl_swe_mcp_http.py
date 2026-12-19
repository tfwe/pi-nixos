#!/usr/bin/env python3
"""Remote WSL2 SWE MCP Streamable HTTP bridge with OAuth 2.1 (PKCE S256).

Binds strictly to loopback (default 127.0.0.1:6769, subpath /swe) for exposure
via Tailscale Funnel and dispatches 9 MCP tools (swe_*) through the existing
``wsl-run`` -> ``hermes-wsl-dispatch`` SSH ForceCommand allowlist (ADR D-41).

Stdlib-only (Python 3.12+); zero external packages required.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess  # noqa: S404
import sys
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any

# Support direct script loading (e.g. tests via importlib) when PYTHONPATH is not set.
if importlib.util.find_spec("mcp_http_core") is None:
    _SCRIPT_DIR = str(Path(__file__).resolve().parent)
    if _SCRIPT_DIR not in sys.path:
        sys.path.insert(0, _SCRIPT_DIR)

from mcp_http_core import (  # noqa: E402
    DEFAULT_PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    BaseMCPHandler,
    BaseMCPServer,
    MCPHttpConfig,
    OAuthStore,
    RateLimiter,
    _clamp_int,
    _parse_int_env,
    derive_public_base_url,
    sanitize_secrets,
)

__all__ = [
    "DEFAULT_BASE_PATH",
    "DEFAULT_HOST",
    "DEFAULT_MAX_OUTPUT_BYTES",
    "DEFAULT_PORT",
    "DEFAULT_PROTOCOL_VERSION",
    "DEFAULT_SCOPE",
    "DEFAULT_WSL_RUN_BIN",
    "MAX_PATCH_BYTES",
    "MAX_READ_WINDOW_LINES",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "TRUNCATION_MARKER",
    "WslRunFn",
    "WslSweConfig",
    "WslSweMCPHandler",
    "WslSweMCPServer",
    "derive_public_base_url",
    "get_mcp_tools",
    "load_config_from_env",
    "main",
    "parse_args",
    "sanitize_text",
    "truncate_output",
]

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 6769
DEFAULT_BASE_PATH = "/swe"
DEFAULT_WSL_RUN_BIN = "/run/current-system/sw/bin/wsl-run"
DEFAULT_MAX_OUTPUT_BYTES = 16384
DEFAULT_SCOPE = "mcp:swe"
MAX_PATCH_BYTES = 262144
MAX_READ_WINDOW_LINES = 300
TRUNCATION_MARKER = "\n... [truncated]"

TOOL_STATUS = "swe_status"
TOOL_READ_FILE = "swe_read_file"
TOOL_DIFF = "swe_diff"
TOOL_BRANCH = "swe_branch"
TOOL_APPLY_PATCH = "swe_apply_patch"
TOOL_CHECK = "swe_check"
TOOL_STAGED_RUN = "swe_staged_run"
TOOL_STAGED_JOB = "swe_staged_job"
TOOL_GITHUB = "swe_github"

_GITHUB_ACTIONS = (
    "commit",
    "push",
    "pr-draft",
    "pr-checks",
    "pr-list",
    "issue-list",
    "issue-view",
    "pr-run-log",
)

WslRunFn = Callable[[list[str], float, str | None], subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class WslSweConfig(MCPHttpConfig):
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    base_path: str = DEFAULT_BASE_PATH
    wsl_run_bin: str = DEFAULT_WSL_RUN_BIN
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    default_scope: str = DEFAULT_SCOPE

    def __post_init__(self) -> None:
        super().__post_init__()
        object.__setattr__(self, "max_output_bytes", max(64, int(self.max_output_bytes)))
        scope = (self.default_scope or "").strip() or DEFAULT_SCOPE
        object.__setattr__(self, "default_scope", scope)


def load_config_from_env() -> WslSweConfig:
    return WslSweConfig(
        host=(os.environ.get("WSL_SWE_MCP_HOST") or DEFAULT_HOST).strip() or DEFAULT_HOST,
        port=_parse_int_env("WSL_SWE_MCP_PORT", DEFAULT_PORT),
        base_path=(os.environ.get("WSL_SWE_MCP_BASE_PATH") or DEFAULT_BASE_PATH).strip()
        or DEFAULT_BASE_PATH,
        wsl_run_bin=(os.environ.get("WSL_SWE_MCP_WSL_RUN") or DEFAULT_WSL_RUN_BIN).strip()
        or DEFAULT_WSL_RUN_BIN,
        oauth_client_id=(os.environ.get("WSL_SWE_MCP_OAUTH_CLIENT_ID") or "").strip(),
        oauth_client_secret=(os.environ.get("WSL_SWE_MCP_OAUTH_CLIENT_SECRET") or "").strip(),
        token_ttl_seconds=_parse_int_env("WSL_SWE_MCP_TOKEN_TTL_SECONDS", 3600),
        code_ttl_seconds=_parse_int_env("WSL_SWE_MCP_CODE_TTL_SECONDS", 300),
    )


def sanitize_text(text: str, config: WslSweConfig) -> str:
    """Redact configured OAuth credentials from any emitted text."""
    return sanitize_secrets(
        text,
        (
            config.oauth_client_secret,
            config.oauth_client_id,
        ),
    )


def truncate_output(text: str, max_bytes: int) -> tuple[str, bool]:
    """Truncate text cleanly on UTF-8 byte boundaries with a trailing marker."""
    encoded = text.encode("utf-8")
    limit = max(0, max_bytes)
    if len(encoded) <= limit:
        return text, False
    prefix = encoded[:limit].decode("utf-8", errors="ignore")
    return prefix + TRUNCATION_MARKER, True


def _make_default_wsl_run(config: WslSweConfig) -> WslRunFn:
    def _run(
        argv: list[str],
        timeout: float,
        stdin_text: str | None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            [config.wsl_run_bin, *argv],
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            input=stdin_text,
            check=False,
        )

    return _run


def _validate_argv(argv: list[str]) -> str | None:
    for token in argv:
        if not isinstance(token, str):
            return "invalid_argument_type"
        if "\x00" in token or "\r" in token or "\n" in token:
            return "argument contains forbidden control character"
    return None


def _parse_optional_int(raw: Any, default: int) -> int | None:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return default
        try:
            return int(text)
        except ValueError:
            return None
    return None


def _parse_positive_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw >= 1 else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text.isdigit():
            return None
        val = int(text)
        return val if val >= 1 else None
    return None


def _run_wsl_command(
    argv: list[str],
    timeout: float,
    config: WslSweConfig,
    wsl_run: WslRunFn,
    *,
    stdin_text: str | None = None,
    truncate: bool = True,
) -> tuple[dict[str, Any], bool]:
    argv_error = _validate_argv(argv)
    if argv_error is not None:
        return {"ok": False, "error": argv_error}, True

    if stdin_text is not None:
        if not isinstance(stdin_text, str):
            return {"ok": False, "error": "stdin payload must be a string"}, True
        if "\x00" in stdin_text:
            return {"ok": False, "error": "stdin payload contains forbidden NUL byte"}, True

    try:
        proc = wsl_run(list(argv), timeout, stdin_text)
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "error": "wsl_command_timeout",
            "timeout_seconds": timeout,
        }, True
    except OSError as exc:
        return {
            "ok": False,
            "error": sanitize_text(f"wsl_run_error: {exc}", config),
        }, True

    stdout = sanitize_text(proc.stdout or "", config)
    stderr = sanitize_text(proc.stderr or "", config)
    stdout_truncated = False
    stderr_truncated = False
    if truncate:
        stdout, stdout_truncated = truncate_output(stdout, config.max_output_bytes)
        stderr, stderr_truncated = truncate_output(stderr, config.max_output_bytes)

    if proc.returncode == 255:
        result: dict[str, Any] = {
            "ok": False,
            "error": "wsl_host_unreachable",
            "hint": "WSL2 PC may be offline or asleep",
        }
        if stderr:
            result["stderr"] = stderr
        if stderr_truncated:
            result["stderr_truncated"] = True
        return result, True

    ok = proc.returncode == 0
    payload: dict[str, Any] = {
        "ok": ok,
        "returncode": proc.returncode,
        "stdout": stdout,
        "stderr": stderr,
    }
    if stdout_truncated or stderr_truncated:
        payload["truncated"] = True
    return payload, not ok


def get_mcp_tools() -> list[dict[str, Any]]:
    return [
        {
            "name": TOOL_STATUS,
            "description": "Show git status (and optional recent git log) on the WSL2 repo.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "include_log": {
                        "type": "boolean",
                        "description": "Include recent commits via git-log (default false).",
                    },
                    "log_count": {
                        "type": "integer",
                        "description": "Number of log entries when include_log is true (1-20, default 5).",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": TOOL_READ_FILE,
            "description": "Read a line-sliced window (max 300 lines) of a repo-relative file on WSL2.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Repo-relative file path to read.",
                    },
                    "start_line": {
                        "type": "integer",
                        "description": "1-based start line (default 1).",
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "1-based inclusive end line (default 200, clamped to max 300 lines).",
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
        {
            "name": TOOL_DIFF,
            "description": "Inspect unstaged or staged git diff on the WSL2 repo.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "cached": {
                        "type": "boolean",
                        "description": "Show staged diff (--cached) when true (default false).",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": TOOL_BRANCH,
            "description": "Sync and checkout a feature branch or clean the WSL2 worktree.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["checkout", "clean"],
                        "description": "Branch action to run.",
                    },
                    "branch": {
                        "type": "string",
                        "description": "Feature branch name (required for checkout).",
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        },
        {
            "name": TOOL_APPLY_PATCH,
            "description": "Apply a unified diff via stdin using wsl-run apply-patch (max 262144 bytes).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "patch": {
                        "type": "string",
                        "description": "Unified diff text passed via stdin.",
                    },
                },
                "required": ["patch"],
                "additionalProperties": False,
            },
        },
        {
            "name": TOOL_CHECK,
            "description": (
                "Run verification checks on WSL2 (py-compile, pytest, check-fast, check-full). "
                "Note: long Nix builds in check-full may time out; swe_staged_run is preferred for heavy runs."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["py-compile", "pytest", "check-fast", "check-full"],
                        "description": "Check mode to run.",
                    },
                    "target": {
                        "type": "string",
                        "description": "Optional repo-relative target path (required .py path for py-compile).",
                    },
                },
                "required": ["mode"],
                "additionalProperties": False,
            },
        },
        {
            "name": TOOL_STAGED_RUN,
            "description": "Launch an asynchronous staged-coder job on WSL2 with task prompt on stdin.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "branch": {
                        "type": "string",
                        "description": "Target feature branch name.",
                    },
                    "title": {
                        "type": "string",
                        "description": "Draft PR title.",
                    },
                    "task": {
                        "type": "string",
                        "description": "Task prompt piped via stdin.",
                    },
                    "repo": {
                        "type": "string",
                        "description": "Allowlisted repo name (default pi-nixos).",
                    },
                    "issue": {
                        "type": "integer",
                        "description": "Optional numeric GitHub issue ID.",
                    },
                },
                "required": ["branch", "title", "task"],
                "additionalProperties": False,
            },
        },
        {
            "name": TOOL_STAGED_JOB,
            "description": "Inspect status, fetch logs, or cancel an asynchronous staged-coder job.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["status", "logs", "cancel"],
                        "description": "Job action to run.",
                    },
                    "job_id": {
                        "type": "string",
                        "description": "Job ID (optional for status; required for logs and cancel).",
                    },
                    "lines": {
                        "type": "integer",
                        "description": "Number of tail log lines (1-200, default 80).",
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        },
        {
            "name": TOOL_GITHUB,
            "description": "Run allowlisted git commit/push and GitHub PR/issue/CI verbs on WSL2.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": list(_GITHUB_ACTIONS),
                        "description": "Git/GitHub verb to invoke.",
                    },
                    "message": {
                        "type": "string",
                        "description": "Commit message piped via stdin (required for commit).",
                    },
                    "title": {
                        "type": "string",
                        "description": "Draft PR title (required for pr-draft).",
                    },
                    "body": {
                        "type": "string",
                        "description": "Draft PR body piped via stdin (for pr-draft).",
                    },
                    "number": {
                        "type": "integer",
                        "description": "PR or issue number (optional for pr-checks, required for issue-view).",
                    },
                    "run_id": {
                        "type": "string",
                        "description": "Numeric GitHub Actions run ID (required for pr-run-log).",
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        },
    ]


def _run_tool_status(
    args: Mapping[str, Any],
    config: WslSweConfig,
    wsl_run: WslRunFn,
) -> tuple[dict[str, Any], bool]:
    status_res, is_err = _run_wsl_command(["status"], 15.0, config, wsl_run)
    if is_err or not bool(args.get("include_log", False)):
        return status_res, is_err

    raw_count = _parse_optional_int(args.get("log_count"), 5)
    if raw_count is None:
        return {"ok": False, "error": "log_count must be an integer"}, True
    clamped = _clamp_int(raw_count, 1, 20)
    log_res, log_err = _run_wsl_command(["git-log", str(clamped)], 15.0, config, wsl_run)
    if log_err:
        return log_res, True
    combined = dict(status_res)
    combined["log"] = log_res.get("stdout", "")
    combined["log_count"] = clamped
    if log_res.get("truncated"):
        combined["truncated"] = True
    return combined, False


def _run_tool_read_file(
    args: Mapping[str, Any],
    config: WslSweConfig,
    wsl_run: WslRunFn,
) -> tuple[dict[str, Any], bool]:
    raw_path = args.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return {"ok": False, "error": "path is required"}, True
    path = raw_path.strip()
    if path.startswith("-"):
        return {"ok": False, "error": "path must be a repo-relative path"}, True

    start_line = _parse_optional_int(args.get("start_line"), 1)
    end_line = _parse_optional_int(args.get("end_line"), 200)
    if start_line is None or end_line is None:
        return {"ok": False, "error": "start_line and end_line must be integers"}, True
    if start_line < 1:
        start_line = 1
    if end_line < start_line:
        return {"ok": False, "error": "end_line must be >= start_line"}, True

    effective_end = min(end_line, start_line + MAX_READ_WINDOW_LINES - 1)
    res, is_err = _run_wsl_command(["read-file", path], 15.0, config, wsl_run, truncate=False)
    if is_err:
        return res, True

    all_lines = str(res.get("stdout") or "").splitlines()
    total_lines = len(all_lines)
    window = all_lines[start_line - 1 : effective_end]
    joined = "\n".join(window)
    content, byte_truncated = truncate_output(joined, config.max_output_bytes)
    actual_end = start_line + len(window) - 1 if window else start_line - 1
    line_truncated = effective_end < end_line and effective_end < total_lines
    return {
        "ok": True,
        "path": path,
        "start_line": start_line,
        "end_line": actual_end,
        "total_lines": total_lines,
        "truncated": byte_truncated or line_truncated,
        "content": content,
    }, False


def _run_tool_diff(
    args: Mapping[str, Any],
    config: WslSweConfig,
    wsl_run: WslRunFn,
) -> tuple[dict[str, Any], bool]:
    argv = ["git-diff", "--cached"] if bool(args.get("cached", False)) else ["git-diff"]
    return _run_wsl_command(argv, 15.0, config, wsl_run)


def _run_tool_branch(
    args: Mapping[str, Any],
    config: WslSweConfig,
    wsl_run: WslRunFn,
) -> tuple[dict[str, Any], bool]:
    action = str(args.get("action") or "").strip()
    if action == "clean":
        return _run_wsl_command(["git-clean"], 20.0, config, wsl_run)
    if action == "checkout":
        raw_branch = args.get("branch")
        if not isinstance(raw_branch, str) or not raw_branch.strip():
            return {"ok": False, "error": "branch is required for checkout"}, True
        branch = raw_branch.strip()
        if branch.startswith("-"):
            return {"ok": False, "error": "branch must not start with '-'"}, True
        branch_err = _validate_argv([branch])
        if branch_err is not None:
            return {"ok": False, "error": branch_err}, True
        sync_res, sync_err = _run_wsl_command(["git-sync"], 20.0, config, wsl_run)
        if sync_err:
            return sync_res, True
        return _run_wsl_command(["git-branch", branch], 20.0, config, wsl_run)
    return {"ok": False, "error": f"unsupported action: {action or '<empty>'}"}, True


def _run_tool_apply_patch(
    args: Mapping[str, Any],
    config: WslSweConfig,
    wsl_run: WslRunFn,
) -> tuple[dict[str, Any], bool]:
    patch = args.get("patch")
    if not isinstance(patch, str) or not patch.strip():
        return {"ok": False, "error": "patch is required"}, True
    if len(patch.encode("utf-8")) > MAX_PATCH_BYTES:
        return {"ok": False, "error": f"patch exceeds {MAX_PATCH_BYTES} bytes"}, True
    return _run_wsl_command(["apply-patch"], 20.0, config, wsl_run, stdin_text=patch)


def _run_tool_check(
    args: Mapping[str, Any],
    config: WslSweConfig,
    wsl_run: WslRunFn,
) -> tuple[dict[str, Any], bool]:
    mode = str(args.get("mode") or "").strip()
    raw_target = args.get("target")
    target = raw_target.strip() if isinstance(raw_target, str) else ""

    if mode == "py-compile":
        if not target or not target.endswith(".py") or target.startswith("-"):
            return {"ok": False, "error": "py-compile requires a non-empty .py target path"}, True
        return _run_wsl_command(["py-compile", target], 20.0, config, wsl_run)
    if mode == "pytest":
        if target and target.startswith("-"):
            return {"ok": False, "error": "pytest target must be a repo-relative path"}, True
        argv = ["pytest", target] if target else ["pytest"]
        return _run_wsl_command(argv, 45.0, config, wsl_run)
    if mode == "check-fast":
        return _run_wsl_command(["check", "--skip-nix-eval"], 45.0, config, wsl_run)
    if mode == "check-full":
        return _run_wsl_command(["check"], 120.0, config, wsl_run)
    return {"ok": False, "error": f"unsupported check mode: {mode or '<empty>'}"}, True


def _run_tool_staged_run(
    args: Mapping[str, Any],
    config: WslSweConfig,
    wsl_run: WslRunFn,
) -> tuple[dict[str, Any], bool]:
    raw_branch = args.get("branch")
    raw_title = args.get("title")
    raw_task = args.get("task")
    raw_repo = args.get("repo")
    repo = raw_repo.strip() if isinstance(raw_repo, str) and raw_repo.strip() else "pi-nixos"

    if not isinstance(raw_branch, str) or not raw_branch.strip():
        return {"ok": False, "error": "branch is required"}, True
    if not isinstance(raw_title, str) or not raw_title.strip():
        return {"ok": False, "error": "title is required"}, True
    if not isinstance(raw_task, str) or not raw_task.strip():
        return {"ok": False, "error": "task is required"}, True
    branch = raw_branch.strip()
    if repo.startswith("-") or branch.startswith("-"):
        return {"ok": False, "error": "repo and branch must not start with '-'"}, True

    issue_val: int | None = None
    if args.get("issue") is not None:
        issue_val = _parse_positive_int(args.get("issue"))
        if issue_val is None:
            return {"ok": False, "error": "issue must be a positive integer"}, True

    argv = ["staged-run", "--repo", repo]
    if issue_val is not None:
        argv.extend(["--issue", str(issue_val)])
    argv.extend([branch, raw_title.strip()])
    return _run_wsl_command(argv, 20.0, config, wsl_run, stdin_text=raw_task)


def _run_tool_staged_job(
    args: Mapping[str, Any],
    config: WslSweConfig,
    wsl_run: WslRunFn,
) -> tuple[dict[str, Any], bool]:
    action = str(args.get("action") or "").strip()
    raw_job_id = args.get("job_id")
    job_id = raw_job_id.strip() if isinstance(raw_job_id, str) else ""
    if job_id and job_id.startswith("-"):
        return {"ok": False, "error": "job_id must not start with '-'"}, True

    if action == "status":
        argv = ["staged-status", job_id] if job_id else ["staged-status"]
        return _run_wsl_command(argv, 15.0, config, wsl_run)
    if action == "logs":
        if not job_id:
            return {"ok": False, "error": "job_id is required for logs"}, True
        raw_lines = _parse_optional_int(args.get("lines"), 80)
        if raw_lines is None:
            return {"ok": False, "error": "lines must be an integer"}, True
        clamped = _clamp_int(raw_lines, 1, 200)
        return _run_wsl_command(["staged-logs", job_id, str(clamped)], 15.0, config, wsl_run)
    if action == "cancel":
        if not job_id:
            return {"ok": False, "error": "job_id is required for cancel"}, True
        return _run_wsl_command(["staged-cancel", job_id], 15.0, config, wsl_run)
    return {"ok": False, "error": f"unsupported action: {action or '<empty>'}"}, True


def _run_tool_github(
    args: Mapping[str, Any],
    config: WslSweConfig,
    wsl_run: WslRunFn,
) -> tuple[dict[str, Any], bool]:
    action = str(args.get("action") or "").strip()
    if action == "commit":
        message = args.get("message")
        if not isinstance(message, str) or not message.strip():
            return {"ok": False, "error": "message is required for commit"}, True
        return _run_wsl_command(["git-commit", "--stdin"], 30.0, config, wsl_run, stdin_text=message)
    if action == "push":
        return _run_wsl_command(["git-push"], 30.0, config, wsl_run)
    if action == "pr-draft":
        title = args.get("title")
        if not isinstance(title, str) or not title.strip():
            return {"ok": False, "error": "title is required for pr-draft"}, True
        raw_body = args.get("body")
        body = raw_body if isinstance(raw_body, str) else ""
        return _run_wsl_command(["pr-draft", title.strip()], 30.0, config, wsl_run, stdin_text=body)
    if action == "pr-checks":
        if args.get("number") is None:
            return _run_wsl_command(["pr-checks"], 30.0, config, wsl_run)
        num = _parse_positive_int(args.get("number"))
        if num is None:
            return {"ok": False, "error": "number must be a positive integer"}, True
        return _run_wsl_command(["pr-checks", str(num)], 30.0, config, wsl_run)
    if action == "pr-list":
        return _run_wsl_command(["pr-list"], 30.0, config, wsl_run)
    if action == "issue-list":
        return _run_wsl_command(["issue-list"], 30.0, config, wsl_run)
    if action == "issue-view":
        num = _parse_positive_int(args.get("number"))
        if num is None:
            return {"ok": False, "error": "number is required and must be a positive integer"}, True
        return _run_wsl_command(["issue-view", str(num)], 30.0, config, wsl_run)
    if action == "pr-run-log":
        raw_run_id = args.get("run_id")
        run_id = raw_run_id.strip() if isinstance(raw_run_id, str) else ""
        if not run_id or not run_id.isdigit() or int(run_id) < 1:
            return {"ok": False, "error": "run_id must be a positive numeric string"}, True
        return _run_wsl_command(["pr-run-log", run_id], 30.0, config, wsl_run)
    return {"ok": False, "error": f"unsupported action: {action or '<empty>'}"}, True


class WslSweMCPHandler(BaseMCPHandler):
    def _default_scope(self) -> str:
        cfg = self.mcp_server.config
        if isinstance(cfg, WslSweConfig):
            return cfg.default_scope
        return DEFAULT_SCOPE

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        bp = self._base_path()
        scope = self._default_scope()

        if path in self._protected_resource_paths():
            base = self._public_base_url()
            self._send_json(
                HTTPStatus.OK,
                {
                    "resource": f"{base}{bp}/mcp",
                    "authorization_servers": [f"{base}{bp}"],
                    "bearer_methods_supported": ["header"],
                    "scopes_supported": [scope],
                },
            )
            return

        if path in self._auth_server_paths():
            base = self._public_base_url()
            self._send_json(
                HTTPStatus.OK,
                {
                    "issuer": f"{base}{bp}",
                    "authorization_endpoint": f"{base}{self._authorize_path()}",
                    "token_endpoint": f"{base}{self._token_path()}",
                    "response_types_supported": ["code"],
                    "grant_types_supported": ["authorization_code"],
                    "token_endpoint_auth_methods_supported": [
                        "client_secret_post",
                        "client_secret_basic",
                    ],
                    "code_challenge_methods_supported": ["S256"],
                    "scopes_supported": [scope],
                },
            )
            return

        if path in self._authorize_paths():
            qs_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            has_scope = any(k == "scope" and v for k, v in qs_pairs)
            query = parsed.query
            if not has_scope:
                filtered = [(k, v) for k, v in qs_pairs if k != "scope"]
                filtered.append(("scope", scope))
                query = urllib.parse.urlencode(filtered)
            self._handle_oauth_authorize(query)
            return

        super().do_GET()


class WslSweMCPServer(BaseMCPServer):
    def __init__(
        self,
        config: WslSweConfig,
        *,
        oauth_store: OAuthStore | None = None,
        rate_limiter: RateLimiter | None = None,
        wsl_run: WslRunFn | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._swe_config = config
        self.wsl_run = wsl_run or _make_default_wsl_run(config)
        super().__init__(
            config,
            handler_class=WslSweMCPHandler,
            oauth_store=oauth_store,
            rate_limiter=rate_limiter,
            clock=clock,
            server_name="wsl-swe-remote-mcp",
            server_version="0.1.0",
        )

    def get_mcp_tools(self) -> list[dict[str, Any]]:
        return get_mcp_tools()

    def call_mcp_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> tuple[dict[str, Any], bool] | None:
        if tool_name == TOOL_STATUS:
            return _run_tool_status(arguments, self._swe_config, self.wsl_run)
        if tool_name == TOOL_READ_FILE:
            return _run_tool_read_file(arguments, self._swe_config, self.wsl_run)
        if tool_name == TOOL_DIFF:
            return _run_tool_diff(arguments, self._swe_config, self.wsl_run)
        if tool_name == TOOL_BRANCH:
            return _run_tool_branch(arguments, self._swe_config, self.wsl_run)
        if tool_name == TOOL_APPLY_PATCH:
            return _run_tool_apply_patch(arguments, self._swe_config, self.wsl_run)
        if tool_name == TOOL_CHECK:
            return _run_tool_check(arguments, self._swe_config, self.wsl_run)
        if tool_name == TOOL_STAGED_RUN:
            return _run_tool_staged_run(arguments, self._swe_config, self.wsl_run)
        if tool_name == TOOL_STAGED_JOB:
            return _run_tool_staged_job(arguments, self._swe_config, self.wsl_run)
        if tool_name == TOOL_GITHUB:
            return _run_tool_github(arguments, self._swe_config, self.wsl_run)
        return None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="WSL2 SWE Remote MCP Streamable HTTP bridge")
    parser.add_argument("--host", default=None, help="Bind host (default: env or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default: env or 6769)")
    parser.add_argument("--base-path", default=None, help="URL mount prefix (default: env or /swe)")
    parser.add_argument("--wsl-run", default=None, help="Path to wsl-run binary")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    base_cfg = load_config_from_env()
    config = WslSweConfig(
        host=args.host if args.host is not None else base_cfg.host,
        port=args.port if args.port is not None else base_cfg.port,
        base_path=args.base_path if args.base_path is not None else base_cfg.base_path,
        wsl_run_bin=args.wsl_run if args.wsl_run is not None else base_cfg.wsl_run_bin,
        oauth_client_id=base_cfg.oauth_client_id,
        oauth_client_secret=base_cfg.oauth_client_secret,
        token_ttl_seconds=base_cfg.token_ttl_seconds,
        code_ttl_seconds=base_cfg.code_ttl_seconds,
    )
    if not config.oauth_client_id or not config.oauth_client_secret:
        print(
            "ERROR: WSL_SWE_MCP_OAUTH_CLIENT_ID and WSL_SWE_MCP_OAUTH_CLIENT_SECRET must be set",
            file=sys.stderr,
        )
        return 1

    server = WslSweMCPServer(config)
    print(
        f"wsl-swe-mcp-http listening on {config.host}:{config.port}{config.base_path}",
        file=sys.stderr,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
