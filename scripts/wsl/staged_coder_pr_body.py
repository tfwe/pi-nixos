#!/usr/bin/env python3
"""Deterministic, zero-LLM PR body builder for staged-coder Stage 4 (ADR D-59).

Enforces ADR D-03 Tier 1 secret/network-identifier hygiene (and net-id-guard parity)
across all rendered PR text before Draft PR creation (ADR D-59).
"""

from __future__ import annotations

import argparse
import re
import subprocess  # noqa: S404
import sys
from pathlib import Path

_TIER1_SECRET_RE = re.compile(
    "|".join(
        [
            r"tskey"
            r"-auth-[A-Za-z0-9_-]+",
            r"AGE-"
            r"SECRET-KEY-[A-Z0-9]+",
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            r"BEGIN [A-Z0-9 ]*PRIVATE KEY",
            r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})",
            r"sk-or-"
            r"v1-[A-Za-z0-9]{16,}",
        ]
    )
)

_TIER1_NET_ID_RE = re.compile(
    "|".join(
        [
            r"\b(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\b",
            r"(?<!\d)100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}(?!\d)(?!/10\b)",
            r"(?<!\d)192\.168\.\d{1,3}\.\d{1,3}(?!\d)",
            r"\b[A-Za-z0-9][A-Za-z0-9.-]*\.ts\.net\b",
        ]
    )
)


# ADR D-03 + net-id-guard hygiene boundary for public GitHub PR descriptions (ADR D-59).
def sanitize_pr_text(text: str) -> tuple[str, int]:
    """Scrub Tier 1 secrets and private/tailnet identifiers (ADR D-03 / net-id-guard)."""
    if not text:
        return "", 0
    cleaned, secret_hits = _TIER1_SECRET_RE.subn("[REDACTED-TIER1]", text)
    cleaned, net_hits = _TIER1_NET_ID_RE.subn("[REDACTED-TIER1]", cleaned)
    return cleaned, secret_hits + net_hits


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _safe_fenced_block(content: str, lang: str = "text") -> str:
    """Render content inside a backtick fence wider than any inner backtick run."""
    normalized = _normalize_newlines(content).strip("\n")
    max_ticks = 2
    run = 0
    for ch in normalized:
        if ch == "`":
            run += 1
            if run > max_ticks:
                max_ticks = run
        else:
            run = 0
    fence = "`" * (max_ticks + 1)
    return f"{fence}{lang}\n{normalized}\n{fence}"


def _format_commit_summary(commit_log: str) -> str:
    """Format git commit log output into a clean Markdown bullet list."""
    normalized = _normalize_newlines(commit_log)
    raw_lines = normalized.splitlines()
    while raw_lines and not raw_lines[-1].strip():
        raw_lines.pop()

    if not any(line.strip() for line in raw_lines):
        return "- Automated staged-coder change."

    has_bullets = any(line.lstrip().startswith(("- ", "* ")) for line in raw_lines if line.strip())
    out_lines: list[str] = []

    if has_bullets:
        for line in raw_lines:
            stripped_right = line.rstrip()
            if not stripped_right.strip():
                continue
            stripped_left = stripped_right.lstrip()
            if (
                (stripped_left.startswith(("- ", "* ")) and len(stripped_right) == len(stripped_left))
                or stripped_right.startswith((" ", "\t"))
            ):
                out_lines.append(stripped_right)
            else:
                out_lines.append(f"  {stripped_right}")
    else:
        for line in raw_lines:
            stripped = line.strip()
            if stripped:
                out_lines.append(f"- {stripped}")

    return "\n".join(out_lines) if out_lines else "- Automated staged-coder change."


def _format_plan_excerpt(
    plan_text: str,
    *,
    max_plan_lines: int,
    max_plan_chars: int,
) -> str:
    """Render a compact Stage 1 plan excerpt inside a collapsible <details> block."""
    normalized = _normalize_newlines(plan_text)
    lines = [line.rstrip() for line in normalized.splitlines() if line.strip()]
    if not lines:
        return ""

    line_cap = max(0, max_plan_lines)
    char_cap = max(0, max_plan_chars)

    selected = lines[:line_cap]
    clipped = len(lines) > line_cap
    excerpt = "\n".join(selected)

    if len(excerpt) > char_cap:
        excerpt = excerpt[:char_cap].rstrip()
        clipped = True

    if clipped:
        excerpt = f"{excerpt}\n... (truncated)" if excerpt else "... (truncated)"

    fenced = _safe_fenced_block(excerpt, "text")
    return (
        "<details><summary>Stage 1 plan excerpt</summary>\n\n"
        f"{fenced}\n\n"
        "</details>"
    )


def render_pr_body(
    *,
    issue_num: str = "",
    commit_log: str = "",
    diff_stat: str = "",
    plan_text: str = "",
    stage1_planner: str = "",
    stage1_fallback_reason: str = "",
    stage2_summary: str = "",
    stage3_verified: bool = True,
    stage4_gates_passed: bool = True,
    max_plan_lines: int = 25,
    max_plan_chars: int = 1800,
    max_total_chars: int = 8000,
) -> str:
    """Render structured PR Markdown body aligned with .github/pull_request_template.md.

    staged-coder.sh invokes this helper in Stage 4 only after Stage 3 verification
    and Stage 4 custody / ADR D-51 gates pass; callers can pass False for
    stage3_verified or stage4_gates_passed to render unchecked boxes.
    """
    sections: list[str] = []

    clean_issue = issue_num.strip()
    if clean_issue:
        sections.append(f"Closes #{clean_issue}")

    clean_commit_log, _ = sanitize_pr_text(commit_log)
    clean_diff_stat, _ = sanitize_pr_text(diff_stat)
    clean_plan_text, plan_hits = sanitize_pr_text(plan_text)
    clean_stage2_raw, _ = sanitize_pr_text(stage2_summary)

    summary_parts = ["## Summary", _format_commit_summary(clean_commit_log)]
    if plan_hits > 0:
        summary_parts.extend(
            ["", "- Stage 1 plan excerpt omitted (Tier 1 hygiene filter triggered)."]
        )
    else:
        plan_excerpt = _format_plan_excerpt(
            clean_plan_text,
            max_plan_lines=max_plan_lines,
            max_plan_chars=max_plan_chars,
        )
        if plan_excerpt:
            summary_parts.extend(["", plan_excerpt])
    sections.append("\n".join(summary_parts))

    clean_diff = _normalize_newlines(clean_diff_stat).strip("\n")
    if clean_diff.strip():
        changes_body = _safe_fenced_block(clean_diff, "text")
    else:
        changes_body = "- (no diff stat available)"
    sections.append(f"## Changes\n{changes_body}")

    s3_box = "x" if stage3_verified else " "
    s4_box = "x" if stage4_gates_passed else " "
    sections.append(
        "\n".join(
            [
                "## Verification",
                f"- [{s3_box}] Local verification gate (`./scripts/check.sh` / `nix flake check`) passed in Stage 3",
                f"- [{s4_box}] Stage 4 custody and ADR D-51 redactor/truncation gates passed",
                "- [ ] Independent fresh-context semantic review of the diff completed",
                "- [ ] Deployed via `nixos-rebuild test` and verified live on the Pi (if applicable)",
                "- [ ] No Tier 1 secrets, IPs, or personal identifiers in tracked files or PR text",
            ]
        )
    )

    planner = sanitize_pr_text(stage1_planner.strip())[0] or "unknown"
    fallback = sanitize_pr_text(stage1_fallback_reason.strip())[0]
    fallback_suffix = f" (fallback: {fallback})" if fallback else ""
    stage2 = clean_stage2_raw.strip() or "unknown"
    sections.append(
        "\n".join(
            [
                "## Orchestrator Metadata",
                "- Pipeline: staged WSL2 orchestrator (ADR D-59)",
                f"- Stage 1 (Plan): `{planner}`{fallback_suffix}",
                f"- Stage 2 (Execute): {stage2}",
            ]
        )
    )

    body = "\n\n".join(sections) + "\n"

    if max_total_chars > 0 and len(body) > max_total_chars:
        suffix = "\n... (truncated)\n"
        if max_total_chars <= len(suffix):
            return suffix[:max_total_chars]
        prefix = body[: max_total_chars - len(suffix)].rstrip("\n")
        body = f"{prefix}{suffix}"

    return body


def _run_git(repo_dir: str, args: list[str]) -> str:
    """Run a read-only git command in repo_dir, returning stdout or empty string on error."""
    if not repo_dir or not Path(repo_dir).exists():
        return ""
    try:
        proc = subprocess.run(  # noqa: S603
            ["git", "-C", repo_dir, *args],  # noqa: S607
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def _read_plan_file(plan_md: str) -> str:
    """Read plan Markdown file safely as UTF-8, returning empty string if missing/unreadable."""
    clean_path = plan_md.strip()
    if not clean_path:
        return ""
    path = Path(clean_path)
    try:
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for generating staged-coder Stage 4 PR bodies."""
    parser = argparse.ArgumentParser(description="Generate structured PR overview Markdown for staged-coder Stage 4")
    parser.add_argument("--issue-num", default="", help="GitHub issue number (optional)")
    parser.add_argument("--repo-dir", default="", help="Git repository directory")
    parser.add_argument("--base-head", default="", help="Base git revision for log/diff stat")
    parser.add_argument("--plan-md", default="", help="Path to Stage 1 plan Markdown file")
    parser.add_argument("--stage1-planner", default="", help="Stage 1 planner identifier")
    parser.add_argument("--stage1-fallback-reason", default="", help="Stage 1 fallback reason if any")
    parser.add_argument("--stage2-summary", default="", help="Stage 2 execution summary")
    parser.add_argument("--output", default="", help="Output file path (writes to stdout if omitted)")
    parser.add_argument("--max-plan-lines", type=int, default=25, help="Max non-empty lines in Stage 1 plan excerpt")
    parser.add_argument("--max-plan-chars", type=int, default=1800, help="Max chars in Stage 1 plan excerpt")
    parser.add_argument("--max-total-chars", type=int, default=8000, help="Hard cap on total PR body characters")
    args = parser.parse_args(argv)

    commit_log = ""
    diff_stat = ""
    base_head = args.base_head.strip()
    if args.repo_dir.strip() and base_head and not base_head.startswith("-"):
        rev_range = f"{base_head}..HEAD"
        commit_log = _run_git(args.repo_dir, ["log", "--reverse", "--format=- %s%n%b", rev_range])
        diff_stat = _run_git(args.repo_dir, ["diff", "--stat", rev_range])

    plan_text = _read_plan_file(args.plan_md)
    body = render_pr_body(
        issue_num=args.issue_num,
        commit_log=commit_log,
        diff_stat=diff_stat,
        plan_text=plan_text,
        stage1_planner=args.stage1_planner,
        stage1_fallback_reason=args.stage1_fallback_reason,
        stage2_summary=args.stage2_summary,
        max_plan_lines=args.max_plan_lines,
        max_plan_chars=args.max_plan_chars,
        max_total_chars=args.max_total_chars,
    )

    if args.output:
        Path(args.output).write_text(body, encoding="utf-8")
    else:
        sys.stdout.write(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
