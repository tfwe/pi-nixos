"""Deterministic unified-diff scanner for Hermes redactor/truncation corruption (Issue #28, ADR D-51)."""

from __future__ import annotations

import re

IGNORE_MARKER = "redactor-gate: ignore"
SKIP_SUFFIXES = (".md", ".markdown", ".lock")
SKIP_PREFIXES = ("secrets/", "tests/fixtures/", "tests/baselines/")
SKIP_EXACT = frozenset({"tests/golden_cases.json"})
CORRUPTION_RE = re.compile(
    r"\*{3,}|\u2026|(?:^|\s)(?:#|//)\s*\.\.\.(?:\s|$)"  # redactor-gate: ignore
    r"|\.\.\.\s*(?:omitted|unchanged|truncated|redacted|rest of)",
    re.IGNORECASE,
)


def _is_skipped_path(rel_path: str) -> bool:
    norm = rel_path.strip()
    return (
        norm.endswith(SKIP_SUFFIXES)
        or norm.startswith(SKIP_PREFIXES)
        or norm in SKIP_EXACT
    )


def scan_diff_for_redactor_corruption(diff_text: str) -> list[str]:
    """Return findings for newly added (+) code/config lines containing redactor/truncation artifacts."""
    current_file = ""
    findings: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            target = line[4:].split("\t", 1)[0].strip()
            current_file = target[2:] if target.startswith("b/") else target
            continue
        if (
            not line.startswith("+")
            or current_file in ("", "/dev/null")
            or _is_skipped_path(current_file)
        ):
            continue
        added = line[1:]
        if IGNORE_MARKER in added:
            continue
        match = CORRUPTION_RE.search(added)
        if match:
            findings.append(
                f"{current_file}: redactor/truncation marker {match.group(0)!r} in added line"
            )
    return findings
