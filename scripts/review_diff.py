#!/usr/bin/env python3
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "anthropic/claude-haiku-5.5"
DEFAULT_FALLBACK_MODELS: tuple[str, ...] = (
    "deepseek/deepseek-v4.1-flash",
)
DEFAULT_ESCALATION_MODEL = "anthropic/claude-sonnet-5.5"
RETRYABLE_HTTP_CODES: frozenset[int] = frozenset({429, 502, 503, 504})
HEAD_CONTEXT_MAX_CHARS = 60_000
HEAD_CONTEXT_PER_FILE_MAX_CHARS = 15_000
HEAD_CONTEXT_SKIP_NAMES: frozenset[str] = frozenset(
    {
        "DECISIONS.md",
        "flake.lock",
        "uv.lock",
        "package-lock.json",
        "Cargo.lock",
        "poetry.lock",
    }
)
HEAD_CONTEXT_SKIP_SUFFIXES: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".age",
        ".enc",
        ".lock",
    }
)


class _RetryableReviewerError(RuntimeError):
    """Raised for transient upstream HTTP errors (429/502/503/504) that warrant model fallback."""
DEFAULT_API_KEY_ENV = "OPENROUTER_API_KEY"

CORE_CONSTITUTION_ADRS: frozenset[str] = frozenset(
    {
        "D-01",
        "D-02",
        "D-03",
        "D-04",
        "D-05",
        "D-06",
        "D-07",
        "D-09",
        "D-41",
        "D-42",
        "D-43",
        "D-44",
        "D-45",
        "D-48",
        "D-51",
    }
)
CONSTITUTION_MAX_CHARS = 20_000
ARCH_INLINE_MAX_CHARS = 15_000
NEW_ADR_ROW_MAX_CHARS = 900
CUSTODY_PREFIXES: tuple[str, ...] = (
    "secrets/",
    ".git/",
    ".github/",
    ".githooks/",
    "scripts/wsl/",
)
CUSTODY_FILES: frozenset[str] = frozenset(
    {
        ".sops.yaml",
        "scripts/review-diff.sh",
        "scripts/review_diff.py",
        "scripts/check.sh",
    }
)
FLAKE_FILES: frozenset[str] = frozenset(
    {
        "flake.nix",
        "flake.lock",
    }
)
CONSTITUTION_FILES: dict[str, tuple[str, str]] = {
    "ARCHITECTURE.md": ("constitution-mutation", "constitution-amendment"),
    "docs/DECISIONS.md": ("constitution-mutation", "constitution-amendment"),
    "AGENTS.md": ("constitution-mutation", "constitution-amendment"),
    "docs/app-flake-contract.md": ("constitution-mutation", "constitution-amendment"),
    "scripts/nix-invariants.nix": ("invariant-weakening", "invariant-addition"),
    "tests/test_nix_eval_invariants.py": ("invariant-weakening", "invariant-addition"),
    "tests/test_structural_invariants.py": ("invariant-weakening", "invariant-addition"),
    "tests/test_dr_and_build_verification.py": ("invariant-weakening", "invariant-addition"),
}
ESCALATING_CLASSIFICATIONS: frozenset[str] = frozenset(
    {
        "custody-path",
        "constitution-mutation",
        "invariant-weakening",
    }
)

SEMANTIC_SYSTEM_PROMPT = """You are a strict, read-only fresh-context code reviewer and constitution gatekeeper for pi-nixos.
You have no write tools and no access to decrypted secrets.
Evaluate ONLY the provided git diff against the 5-point Review Checklist and the Base-Branch Constitution (when provided).
Unified diff polarity rules:
- Lines starting with '-' are REMOVED by this PR and do NOT exist after the patch. Never report a removed '-' line as still present.
- Lines starting with '+' are ADDED by this PR; unchanged context lines begin with a single space.
- Do not report hypothetical failures that contradict explicit guards, tests, or removals shown in the diff.
- Deterministic CI boundary: The separate deterministic CI job already runs ruff, mypy, statix, shellcheck, nix eval, and pytest. Never flag symbols, imports, fixtures, or helpers outside a diff hunk as undefined or missing unless the entire file is shown untruncated (without "[file truncated to budget]") in "## Touched File Context (HEAD)".
Respond with a single JSON object (no surrounding prose) with this exact schema:
{
  "verdict": "PASS" | "VIOLATION" | "NEEDS-HUMAN",
  "summary": "1-2 sentence summary of the review",
  "findings": [
    {
      "file": "relative/path/to/file",
      "line": 42,
      "severity": "error" | "warning",
      "message": "concise actionable finding",
      "adr_id": "optional D-XX from Base-Branch Constitution (cite ONLY ADR IDs present there; never invent an ADR ID)",
      "confidence": "high" | "medium",
      "rule": "optional short rule/invariant identifier",
      "checklist_item": "optional checklist item number (1-5) the finding violates",
      "remediation": "concrete copy-pasteable fix action a coding agent can apply"
    }
  ]
}
"adr_id", "confidence", "rule", "checklist_item", and "remediation" are optional but should be filled whenever applicable; every error-level finding MUST include a concrete "remediation" fix action.
Verdict rules:
- Reserve severity "error" and verdict "VIOLATION" for concrete bugs, architectural ADR violations, reintroduced Cut-permanently/rejected patterns, cross-file inconsistencies, systemd/security boundary issues, Tier 1 leaks, or missing ADRs/tests on durable architectural or security invariant changes.
- Use severity "warning" with verdict "PASS" for minor nits, style suggestions, wording tweaks, or non-blocking doc/CI-hygiene observations.
- Use "NEEDS-HUMAN" if there is no clear violation, but the diff involves ambiguous architectural trade-offs or custody/constitution boundary questions that warrant human review.
- Otherwise use "PASS" with an empty findings list (or warning-only notes)."""


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=check,
    )


def _resolve_repo(repo_arg: str | None) -> Path:
    if repo_arg:
        return Path(repo_arg).resolve()
    proc = subprocess.run(  # noqa: S603
        ["git", "rev-parse", "--show-toplevel"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    return Path(proc.stdout.strip()).resolve()


def _ref_exists(repo: Path, ref: str) -> bool:
    return _git(repo, "rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0


def _resolve_base(repo: Path, base_arg: str | None) -> str:
    if base_arg:
        if not _ref_exists(repo, base_arg):
            raise RuntimeError(f"Base git ref not found: {base_arg}")
        return base_arg

    gh_base = os.environ.get("GITHUB_BASE_REF", "").strip()
    candidates: list[str] = []
    if gh_base:
        candidates.extend([f"origin/{gh_base}", gh_base])
    candidates.extend(["origin/main", "main", "HEAD~1", "HEAD"])
    for cand in candidates:
        if _ref_exists(repo, cand):
            return cand
    raise RuntimeError("Could not resolve a base git ref")


def _changed_files(repo: Path, base: str, head: str, diff_filter: str | None = None) -> list[str]:
    args = ["diff", "--name-only"]
    if diff_filter:
        args.append(f"--diff-filter={diff_filter}")
    args.append(f"{base}...{head}")
    out = _git(repo, *args).stdout.splitlines()
    return [line.strip() for line in out if line.strip()]


_ADR_ROW_RE = re.compile(
    r"^\|\s*\*\*(D-\d+)\*\*\s*\|\s*(.*?)\s*\|\s*(.*?)\s*\|\s*(.*?)\s*\|\s*(.*?)\s*\|$",
    re.MULTILINE,
)
_CUT_PERMANENTLY_RE = re.compile(r"^-\s*\*\*Cut permanently.*$", re.MULTILINE)
_GENERIC_FILENAME_STEMS: frozenset[str] = frozenset(
    {"__init__", "init", "main", "test", "tests", "readme", "index"}
)
_PARENT_ROUTING_STEMS: frozenset[str] = frozenset({"__init__", "init", "main", "index"})
_NON_ROUTING_STEMS: frozenset[str] = _GENERIC_FILENAME_STEMS | frozenset({"hermes", "flake"})
_NON_ROUTING_FILES: frozenset[str] = frozenset(
    {
        "architecture.md",
        "docs/decisions.md",
        "agents.md",
        "contributing.md",
        "readme.md",
        "flake.lock",
        "scripts/check.sh",
        "scripts/nix-invariants.nix",
        "tests/test_structural_invariants.py",
        "tests/test_nix_eval_invariants.py",
    }
)


def _is_adr_diff_relevant(decision: str, enforcement: str, changed_files: list[str]) -> bool:
    haystack = f"{decision}\n{enforcement}".lower()
    for rel in changed_files:
        rel_low = rel.lower()
        if rel_low in _NON_ROUTING_FILES:
            continue
        p = Path(rel)
        name_low = p.name.lower()
        stem = p.stem.lower()
        if rel_low in haystack:
            return True
        if stem not in _GENERIC_FILENAME_STEMS and name_low in haystack:
            return True
        if (
            len(stem) >= 3
            and stem not in _NON_ROUTING_STEMS
            and re.search(rf"(?<![A-Za-z0-9_-]){re.escape(stem)}(?![A-Za-z0-9_-])", haystack)
        ):
            return True
        if stem in _PARENT_ROUTING_STEMS and len(p.parts) >= 2:
            parent_low = p.parent.name.lower()
            if (
                len(parent_low) >= 3
                and parent_low not in _NON_ROUTING_STEMS
                and re.search(
                    rf"(?<![A-Za-z0-9_-]){re.escape(parent_low)}(?![A-Za-z0-9_-])", haystack
                )
            ):
                return True
    return False


def _load_trusted_constitution(
    repo: Path, base: str, changed_files: list[str]
) -> tuple[str, frozenset[str]]:
    """Load ARCHITECTURE.md + docs/DECISIONS.md strictly from base ref via git show."""
    arch_proc = _git(repo, "show", f"{base}:ARCHITECTURE.md", check=False)
    arch_text = arch_proc.stdout if arch_proc.returncode == 0 else ""

    dec_proc = _git(repo, "show", f"{base}:docs/DECISIONS.md", check=False)
    decisions_text = dec_proc.stdout if dec_proc.returncode == 0 else ""
    decisions_present = bool(decisions_text.strip())

    rows = _ADR_ROW_RE.findall(decisions_text) or _ADR_ROW_RE.findall(arch_text)
    cut_match = _CUT_PERMANENTLY_RE.search(arch_text) if arch_text else None
    include_arch_full = (
        bool(arch_text.strip())
        and len(arch_text) <= ARCH_INLINE_MAX_CHARS
        and (decisions_present or not _ADR_ROW_RE.search(arch_text))
    )
    valid_ids = frozenset(row[0] for row in rows)

    summarized_in_arch: set[str] = set()
    if include_arch_full:
        for line in arch_text.splitlines():
            if line.startswith("|"):
                first_col = line.split("|", 2)[1]
                summarized_in_arch.update(re.findall(r"\bD-\d+\b", first_col))

    core_extra_rows: list[tuple[int, str]] = []
    diff_only_rows: list[tuple[int, str]] = []
    for adr_id, decision, _why, rejected, enforcement in rows:
        is_diff = _is_adr_diff_relevant(decision, enforcement, changed_files)
        is_core_extra = (
            adr_id in CORE_CONSTITUTION_ADRS
            and (not include_arch_full or adr_id not in summarized_in_arch)
        )
        if not (is_diff or is_core_extra):
            continue
        adr_num = int(adr_id.split("-", 1)[1])
        formatted = f"- {adr_id}: {decision} | Rejected: {rejected}"
        if is_core_extra:
            core_extra_rows.append((adr_num, formatted))
        else:
            diff_only_rows.append((adr_num, formatted))

    if not (include_arch_full or cut_match is not None or core_extra_rows or diff_only_rows):
        return "", valid_ids

    if arch_text.strip() and decisions_present:
        header = f"## Base-Branch Constitution ({base}:ARCHITECTURE.md + {base}:docs/DECISIONS.md)"
    elif decisions_present:
        header = f"## Base-Branch Constitution ({base}:docs/DECISIONS.md)"
    else:
        header = f"## Base-Branch Constitution ({base}:ARCHITECTURE.md)"

    parts: list[str] = [header]
    if include_arch_full:
        parts.append(arch_text.strip())
    elif cut_match is not None:
        parts.append(cut_match.group(0))

    if core_extra_rows or diff_only_rows:
        prefix_len = len("\n".join(parts)) + len("\n### Core & Diff-Relevant ADRs")
        budget = max(0, CONSTITUTION_MAX_CHARS - prefix_len - 80)
        kept: list[tuple[int, str]] = []
        used = 0
        dropped = 0
        # Keep non-summarized Core ADRs first, then pack diff-relevant ADRs newest-first
        prioritized = sorted(core_extra_rows, key=lambda item: item[0]) + sorted(
            diff_only_rows, key=lambda item: item[0], reverse=True
        )
        for adr_num, line in prioritized:
            cost = len(line) + 1
            if used + cost <= budget:
                kept.append((adr_num, line))
                used += cost
            else:
                dropped += 1
        kept_asc = [line for _, line in sorted(kept, key=lambda item: item[0])]
        parts.append("### Core & Diff-Relevant ADRs")
        parts.extend(kept_asc)
        if dropped:
            parts.append(f"... [{dropped} older ADR(s) omitted to budget]")

    rendered = "\n".join(parts)
    if len(rendered) > CONSTITUTION_MAX_CHARS:
        suffix = "\n... [constitution truncated to budget]"
        rendered = rendered[: CONSTITUTION_MAX_CHARS - len(suffix)].rstrip() + suffix
    return rendered, valid_ids


def _detect_constitution_touches(
    repo: Path, base: str, head: str, changed: list[str]
) -> list[dict[str, str]]:
    """Classify changed protected custody (Tier A) and constitution/invariant (Tier B) paths."""
    touches: list[dict[str, str]] = []
    seen: set[str] = set()
    for rel in changed:
        if rel in seen:
            continue
        seen.add(rel)
        if rel in CUSTODY_FILES or any(rel.startswith(pref) for pref in CUSTODY_PREFIXES):
            touches.append({"path": rel, "tier": "A", "classification": "custody-path"})
        elif rel in FLAKE_FILES:
            touches.append({"path": rel, "tier": "B", "classification": "flake-dependency"})
        elif rel in CONSTITUTION_FILES:
            diff_out = _git(repo, "diff", "-U0", f"{base}...{head}", "--", rel, check=False).stdout
            has_removal = any(
                line.startswith("-") and not line.startswith("--- ")
                for line in diff_out.splitlines()
            )
            del_cls, add_cls = CONSTITUTION_FILES[rel]
            touches.append(
                {
                    "path": rel,
                    "tier": "B",
                    "classification": del_cls if has_removal else add_cls,
                }
            )
    return touches


def _build_head_file_context(repo: Path, head: str, changed: list[str]) -> str:
    """Include budgeted HEAD file contents for touched non-lock, non-secret text files."""
    sections: list[str] = []
    remaining = HEAD_CONTEXT_MAX_CHARS
    ordered = [p for p in changed if Path(p).suffix.lower() != ".md"] + [
        p for p in changed if Path(p).suffix.lower() == ".md"
    ]
    for rel in ordered:
        if remaining <= 256:
            sections.append("... [remaining touched files omitted due to context budget]")
            break
        p = Path(rel)
        if (
            rel.startswith("secrets/")
            or p.name in HEAD_CONTEXT_SKIP_NAMES
            or p.suffix.lower() in HEAD_CONTEXT_SKIP_SUFFIXES
        ):
            continue
        proc = _git(repo, "show", f"{head}:{rel}", check=False)
        if proc.returncode != 0:
            continue
        content = proc.stdout
        if not content.strip() or "\x00" in content:
            continue
        limit = min(HEAD_CONTEXT_PER_FILE_MAX_CHARS, remaining)
        if len(content) > limit:
            suffix = "\n... [file truncated to budget]"
            content = content[: max(0, limit - len(suffix))].rstrip() + suffix
        block = f"### {rel}\n```\n{content.rstrip()}\n```"
        sections.append(block)
        remaining -= len(block) + 2
    if not sections:
        return ""
    return "## Touched File Context (HEAD)\n" + "\n\n".join(sections)


def _adr_ledger_rel_path(repo: Path) -> str:
    """Return the active ADR ledger path matching _check_adr_numbering."""
    if (repo / "docs" / "DECISIONS.md").is_file():
        return "docs/DECISIONS.md"
    return "ARCHITECTURE.md"


def _build_review_prompt_and_adrs(
    repo: Path, base: str, head: str
) -> tuple[str, frozenset[str]]:
    changed = _changed_files(repo, base, head)
    stat = _git(repo, "diff", "--stat", f"{base}...{head}").stdout.strip()
    diff = _git(repo, "diff", f"{base}...{head}").stdout
    constitution_block, valid_adrs = _load_trusted_constitution(repo, base, changed)
    head_context_block = _build_head_file_context(repo, head, changed)
    adr_ledger_rel = _adr_ledger_rel_path(repo)

    checklist = [
        "1. Cross-file consistency: Nix units/paths, structural/nix-eval tests (tests/test_structural_invariants.py, tests/test_nix_eval_invariants.py, scripts/nix-invariants.nix per ADR D-48), CI workflow, docs, and tests agree.",
        "2. Systemd & security boundaries: User/Group, UMask, ProtectSystem/ProtectHome/PrivateTmp, tmpfiles, ordering.",
        "3. SOPS Tier 1 hygiene: zero plaintext secrets, Tailscale/private IPs, MACs, or personal PII in tracked files.",
        f"4. ADR parity: durable architectural, security, custody, or cross-module contract changes have a monotonic D-NN ADR in {adr_ledger_rel} and a matching structural/nix-eval test (per ADR D-48; never demand raw scripts/check.sh grep ratchets). Minor doc, comment, or CI-hygiene fixes and pure bug-fix/tuning PRs with test ratchets do not require a new ADR.",
        "5. Test coverage: unit/eval tests cover both pass and failure modes without weakening assertions.",
    ]

    lines = [
        "# Fresh-Context Read-Only Semantic Diff Review",
        f"Repo: {repo}",
        f"Range: {base}...{head}",
        "",
        "## Review Checklist",
        *checklist,
        "",
    ]
    if constitution_block:
        lines.extend([constitution_block, ""])
    lines.append("## Changed Files")
    if changed:
        lines.extend(f"- {path}" for path in changed)
    else:
        lines.append("(none)")
    lines.extend(
        [
            "",
            "## Diff Stat",
            stat or "(empty diff)",
        ]
    )
    if head_context_block:
        lines.extend(["", head_context_block])
    lines.extend(
        [
            "",
            "## Full Diff",
            diff.rstrip() if diff.strip() else "(empty diff)",
        ]
    )
    return "\n".join(lines), valid_adrs


def _build_review_prompt(repo: Path, base: str, head: str) -> str:
    prompt, _ = _build_review_prompt_and_adrs(repo, base, head)
    return prompt


def _print_review_prompt(repo: Path, base: str, head: str) -> int:
    print(_build_review_prompt(repo, base, head))
    return 0


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*\n?", "", text)
        text = re.sub(r"\n?```\s*$", "", text)
    return text.strip()


def _normalize_finding(item: Any) -> dict[str, Any] | None:
    """Normalize one reviewer finding into a structured dict; never raises.

    Accepts full dicts, partial dicts, or plain strings. Returns None for
    empty findings. Optional fields (adr_id, rule, checklist_item, remediation)
    are preserved only when non-empty; confidence defaults to "medium",
    severity defaults to "error", and non-numeric line values normalize to None.
    """
    if isinstance(item, dict):
        fpath = str(item.get("file") or "").strip() or "<unknown>"
        raw_line = item.get("line")
        line: int | None = None
        if isinstance(raw_line, int) and not isinstance(raw_line, bool):
            line = raw_line
        elif raw_line is not None and str(raw_line).strip() != "":
            try:
                line = int(str(raw_line).strip())
            except ValueError:
                line = None
        severity = str(item.get("severity") or "").strip().lower() or "error"
        message = str(item.get("message") or "").strip()
        if fpath == "<unknown>" and line is None and not message:
            return None
        conf_raw = str(item.get("confidence") or "").strip().lower()
        confidence = "high" if conf_raw == "high" else "medium"
        finding: dict[str, Any] = {
            "file": fpath,
            "line": line,
            "severity": severity,
            "confidence": confidence,
            "message": message,
        }
        adr_id = str(item.get("adr_id") or "").strip().upper()
        if adr_id:
            finding["adr_id"] = adr_id
        for key in ("rule", "checklist_item", "remediation"):
            value = str(item.get(key) or "").strip()
            if value:
                finding[key] = value
        return finding
    text = str(item).strip()
    if not text:
        return None
    return {
        "file": "<unknown>",
        "line": None,
        "severity": "error",
        "confidence": "medium",
        "message": text,
    }


def _format_finding(finding: dict[str, Any]) -> str:
    fpath = str(finding.get("file") or "<unknown>")
    line = finding.get("line")
    loc = f"{fpath}:{line}" if line is not None else fpath
    sev = str(finding.get("severity") or "error")
    adr_id = str(finding.get("adr_id") or "").strip()
    msg = str(finding.get("message") or "")
    if adr_id:
        return f"{loc}: [{sev}] [{adr_id}] {msg}".strip()
    return f"{loc}: [{sev}] {msg}".strip()


def _parse_semantic_verdict(
    raw_content: str, *, valid_adrs: frozenset[str] | None = None
) -> dict[str, Any]:
    cleaned = _strip_json_fences(raw_content)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Reviewer returned non-JSON response: {exc}") from exc

    if not isinstance(parsed, dict):
        raise RuntimeError("Reviewer JSON response must be an object")

    verdict = str(parsed.get("verdict") or "").strip().upper()
    if verdict not in {"PASS", "VIOLATION", "NEEDS-HUMAN"}:
        raise RuntimeError(
            f"Invalid reviewer verdict {verdict!r}; expected PASS, VIOLATION, or NEEDS-HUMAN"
        )

    summary = str(parsed.get("summary") or "").strip()
    raw_findings = parsed.get("findings")
    if raw_findings is None:
        raw_findings = []
    if not isinstance(raw_findings, list):
        raise RuntimeError("Reviewer JSON 'findings' must be a list")

    findings: list[dict[str, Any]] = []
    stripped_any = False
    for item in raw_findings:
        normalized = _normalize_finding(item)
        if normalized is None:
            continue
        if (
            valid_adrs is not None
            and "adr_id" in normalized
            and normalized["adr_id"] not in valid_adrs
        ):
            normalized.pop("adr_id", None)
            msg = str(normalized.get("message") or "").strip()
            normalized["message"] = f"{msg} (unverified ADR citation stripped)".strip()
            normalized["severity"] = "warning"
            stripped_any = True
        findings.append(normalized)

    if (
        verdict == "VIOLATION"
        and stripped_any
        and not any(f.get("severity") == "error" for f in findings)
    ):
        verdict = "NEEDS-HUMAN"

    return {
        "verdict": verdict,
        "summary": summary,
        "findings": findings,
    }


def _call_semantic_reviewer(
    prompt: str,
    *,
    base_url: str,
    model: str,
    api_key: str,
    timeout: float,
    valid_adrs: frozenset[str] | None = None,
) -> dict[str, Any]:
    endpoint = f"{base_url.rstrip('/')}/chat/completions"
    scheme = urllib.parse.urlparse(endpoint).scheme.lower()
    if scheme not in {"http", "https"}:
        raise RuntimeError(f"Unsupported semantic reviewer URL scheme {scheme!r}: {endpoint}")
    payload = {
        "model": model,
        "temperature": 0.0,
        "messages": [
            {"role": "system", "content": SEMANTIC_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
    }
    req = urllib.request.Request(  # noqa: S310
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "pi-nixos-review-diff/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        msg = f"HTTP {exc.code} from {endpoint} (model={model}): {err_body[:300]}"
        if exc.code in RETRYABLE_HTTP_CODES:
            raise _RetryableReviewerError(msg) from exc
        raise RuntimeError(msg) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error calling {endpoint}: {exc.reason}") from exc

    try:
        data = json.loads(body)
        content = data["choices"][0]["message"]["content"]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        raise _RetryableReviewerError(f"Malformed chat/completions payload (model={model}): {exc}") from exc

    if not isinstance(content, str) or not content.strip():
        raise _RetryableReviewerError(f"Reviewer returned empty message content (model={model})")

    try:
        return _parse_semantic_verdict(content, valid_adrs=valid_adrs)
    except (ValueError, RuntimeError) as exc:
        raise _RetryableReviewerError(f"Unparseable reviewer JSON (model={model}): {exc}") from exc


RETRY_POLICY: dict[str, Any] = {
    "max_auto_remediation_retries": 1,
    "on_exhausted": "escalate to human review; no further auto-retries",
}


def _write_remediation(path: Path, result: dict[str, Any]) -> None:
    """Write the deterministic bounce-back remediation JSON (VIOLATION only)."""
    payload = {
        "verdict": result["verdict"],
        "summary": result["summary"],
        "retry_policy": RETRY_POLICY,
        "findings": result["findings"],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _should_escalate_result(result: dict[str, Any]) -> bool:
    """Escalate to a stronger reasoning model when the primary model is uncertain."""
    verdict = str(result.get("verdict") or "").upper()
    if verdict == "NEEDS-HUMAN":
        return True
    if verdict == "VIOLATION":
        errors = [
            f
            for f in (result.get("findings") or [])
            if isinstance(f, dict) and str(f.get("severity") or "error").lower() == "error"
        ]
        if errors and not any(str(f.get("confidence") or "").lower() == "high" for f in errors):
            return True
    return False


def _run_semantic_review(
    repo: Path,
    base: str,
    head: str,
    *,
    base_url: str,
    model: str,
    fallback_models: tuple[str, ...] = DEFAULT_FALLBACK_MODELS,
    escalation_model: str = DEFAULT_ESCALATION_MODEL,
    api_key_env: str,
    timeout: float,
    allow_missing_credentials: bool,
    output_format: str,
    emit_remediation: Path | None,
) -> int:
    as_json = output_format == "json"
    api_key = os.environ.get(api_key_env, "").strip()
    if not api_key:
        msg = f"missing credential env var {api_key_env}"
        if allow_missing_credentials:
            if as_json:
                print(json.dumps({"verdict": "SKIP", "reason": msg, "findings": []}, indent=2))
            else:
                print(f"[review-diff] SKIP semantic: {msg}")
            return 0
        if as_json:
            print(json.dumps({"verdict": "ERROR", "reason": msg, "findings": []}, indent=2))
        else:
            print(f"[review-diff] FAIL semantic: {msg}", file=sys.stderr)
        return 1

    changed = _changed_files(repo, base, head)
    diff_text = _git(repo, "diff", f"{base}...{head}").stdout
    protected_paths = _detect_constitution_touches(repo, base, head, changed)
    if not changed and not diff_text.strip():
        result: dict[str, Any] = {
            "verdict": "PASS",
            "summary": "Empty diff; nothing to review.",
            "findings": [],
        }
    else:
        prompt, valid_adrs = _build_review_prompt_and_adrs(repo, base, head)
        candidates: list[str] = []
        for candidate in (model, *fallback_models):
            cleaned = candidate.strip()
            if cleaned and cleaned not in candidates:
                candidates.append(cleaned)

        last_retryable: Exception | None = None
        result = {}
        for idx, candidate in enumerate(candidates):
            try:
                result = _call_semantic_reviewer(
                    prompt,
                    base_url=base_url,
                    model=candidate,
                    api_key=api_key,
                    timeout=timeout,
                    valid_adrs=valid_adrs,
                )
                result["model_used"] = candidate
                last_retryable = None
                break
            except _RetryableReviewerError as exc:
                last_retryable = exc
                if idx + 1 < len(candidates):
                    print(
                        f"[review-diff] WARN semantic: {candidate} transient error ({exc}); "
                        f"falling back to {candidates[idx + 1]}",
                        file=sys.stderr,
                    )
                    continue
            except Exception as exc:
                if as_json:
                    print(json.dumps({"verdict": "ERROR", "reason": str(exc), "findings": []}, indent=2))
                else:
                    print(f"[review-diff] FAIL semantic: {exc}", file=sys.stderr)
                return 1

        if last_retryable is not None:
            reason = f"All semantic reviewer models failed ({', '.join(candidates)}): {last_retryable}"
            if as_json:
                print(json.dumps({"verdict": "ERROR", "reason": reason, "findings": []}, indent=2))
            else:
                print(f"[review-diff] FAIL semantic: {reason}", file=sys.stderr)
            return 1

        esc_model = escalation_model.strip()
        if (
            esc_model
            and result.get("model_used")
            and esc_model != result["model_used"]
            and _should_escalate_result(result)
        ):
            primary_model = str(result["model_used"])
            try:
                escalated = _call_semantic_reviewer(
                    prompt,
                    base_url=base_url,
                    model=esc_model,
                    api_key=api_key,
                    timeout=timeout,
                    valid_adrs=valid_adrs,
                )
                escalated["model_used"] = esc_model
                escalated["escalated_from"] = primary_model
                result = escalated
            except Exception as exc:
                print(
                    f"[review-diff] WARN semantic: escalation to {esc_model} failed ({exc}); "
                    f"keeping {primary_model} verdict",
                    file=sys.stderr,
                )

    result["protected_paths"] = protected_paths
    escalating_touches = [
        t for t in protected_paths if t.get("classification") in ESCALATING_CLASSIFICATIONS
    ]
    if result["verdict"] == "PASS" and escalating_touches:
        result["verdict"] = "NEEDS-HUMAN"
    result["needs_human"] = bool(escalating_touches) or result["verdict"] == "NEEDS-HUMAN"

    if as_json:
        print(json.dumps(result, indent=2))
    else:
        verdict = result["verdict"]
        summary = result["summary"] or "(no summary)"
        cited_adrs: list[str] = []
        for f in result["findings"]:
            aid = str(f.get("adr_id") or "").strip()
            if aid and aid not in cited_adrs:
                cited_adrs.append(aid)
        if verdict == "VIOLATION" and cited_adrs:
            verdict_label = f"VIOLATION [{', '.join(cited_adrs)}]"
        else:
            verdict_label = verdict
        print(f"[review-diff] semantic {verdict_label}: {summary}")
        for touch in protected_paths:
            print(
                f"  - [protected Tier {touch['tier']}] {touch['path']} ({touch['classification']})"
            )
        for finding in result["findings"]:
            print(f"  - {_format_finding(finding)}")

    if emit_remediation is not None and result["verdict"] == "VIOLATION":
        _write_remediation(emit_remediation, result)
        if not as_json:
            print(
                f"[review-diff] remediation written to {emit_remediation} "
                f"({len(result['findings'])} finding(s))"
            )

    if result["verdict"] == "PASS":
        return 0
    if result["verdict"] == "NEEDS-HUMAN":
        return 2
    return 1


def _check_adr_numbering(
    repo: Path, base: str | None = None, head: str | None = None
) -> tuple[bool, str]:
    del head  # working-tree ledger checked against base for newly added rows
    rel_label = _adr_ledger_rel_path(repo)
    ledger = repo / rel_label
    arch = repo / "ARCHITECTURE.md"
    row_num_re = re.compile(r"^\|\s*\*\*D-(\d+)\*\*\s*\|", re.MULTILINE)
    if not ledger.is_file():
        return True, "SKIP adr-numbering (docs/DECISIONS.md and ARCHITECTURE.md absent)"
    if (
        rel_label == "docs/DECISIONS.md"
        and arch.is_file()
        and row_num_re.search(arch.read_text(encoding="utf-8"))
    ):
        return (
            False,
            "ARCHITECTURE.md must not duplicate '| **D-NN** |' ledger rows once docs/DECISIONS.md exists",
        )

    text = ledger.read_text(encoding="utf-8")
    nums: list[int] = []
    parsed_rows: list[tuple[int, str]] = []
    for line in text.splitlines():
        m = row_num_re.match(line)
        if m:
            num = int(m.group(1))
            nums.append(num)
            parsed_rows.append((num, line))
    if not nums:
        return False, f"No '| **D-NN** |' ADR rows found in {rel_label}"
    expected = list(range(1, len(nums) + 1))
    if nums != expected:
        return False, f"ADR numbering in {rel_label} is not monotonic 1..{len(nums)}: got {nums}"

    if base is not None and rel_label == "docs/DECISIONS.md":
        found_base_ledger = False
        base_max = 0
        for ref_path in (f"{base}:docs/DECISIONS.md", f"{base}:ARCHITECTURE.md"):
            proc = _git(repo, "show", ref_path, check=False)
            if proc.returncode == 0 and proc.stdout.strip():
                base_nums = [int(m) for m in row_num_re.findall(proc.stdout)]
                if base_nums:
                    base_max = max(base_nums)
                    found_base_ledger = True
                    break
        if found_base_ledger:
            for num, line in parsed_rows:
                if num > base_max and len(line) > NEW_ADR_ROW_MAX_CHARS:
                    return (
                        False,
                        f"Newly added ADR D-{num:02d} in docs/DECISIONS.md is {len(line)} chars "
                        f"(> {NEW_ADR_ROW_MAX_CHARS} limit); keep ADR rows concise",
                    )

    return True, f"ADR numbering monotonic D-01..D-{nums[-1]:02d} ({len(nums)} rows in {rel_label})"


def _check_systemd_unit_coverage(repo: Path, base: str, head: str) -> tuple[bool, str]:
    diff_out = _git(repo, "diff", "-U0", f"{base}...{head}", "--", "modules/*.nix").stdout
    if not diff_out.strip():
        return True, "No modules/*.nix diff to check for systemd units"

    unit_re = re.compile(
        r'^\+[^\n]*systemd\.(?:services|timers|paths)\.(?:"([^"]+)"|([A-Za-z0-9_@-]+))\s*='
    )
    units: list[str] = []
    for line in diff_out.splitlines():
        if line.startswith("+++"):
            continue
        m = unit_re.match(line)
        if m:
            name = (m.group(1) or m.group(2) or "").strip()
            if name and name not in units:
                units.append(name)

    if not units:
        return True, "No added/edited systemd units in modules/*.nix diff"

    coverage_paths = [
        repo / "scripts" / "check.sh",
        repo / "scripts" / "nix-invariants.nix",
        repo / "tests" / "test_nix_eval_invariants.py",
    ]
    existing_paths = [f for f in coverage_paths if f.is_file()]
    if not existing_paths:
        return False, f"scripts/check.sh missing while modules/*.nix defines units: {units}"
    combined_text = "\n".join(f.read_text(encoding="utf-8") for f in existing_paths)
    missing = [u for u in units if u not in combined_text]
    if missing:
        return (
            False,
            f"Systemd unit(s) added/edited in modules/*.nix lack coverage in check.sh / nix-invariants: {missing}",
        )
    return True, f"All {len(units)} added/edited systemd unit(s) referenced in invariant checks: {units}"


def _check_soul_and_skills_sync(repo: Path, base: str, head: str, changed: list[str]) -> tuple[bool, str]:
    soul_path = repo / "modules" / "hermes" / "SOUL.md"
    if soul_path.is_file():
        soul_text = soul_path.read_text(encoding="utf-8")
        lines = soul_text.splitlines()
        if len(lines) > 100:
            return False, f"modules/hermes/SOUL.md has {len(lines)} lines (> 100 limit)"
        if "~/" in soul_text:
            return False, "modules/hermes/SOUL.md contains bare '~/'"
        if re.search(r"(?<![\w-])sm-search(?![\w-])", soul_text):
            return False, "modules/hermes/SOUL.md references retired 'sm-search'"

    skills_dir = repo / "skills-core"
    if skills_dir.is_dir():
        for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
            text = skill_md.read_text(encoding="utf-8")
            if not text.startswith("---\n") or "name:" not in text or "description:" not in text:
                return False, f"{skill_md.relative_to(repo)} missing YAML frontmatter (name/description)"
            if re.search(r"(?<![\w-])sm-search(?![\w-])", text):
                return False, f"{skill_md.relative_to(repo)} references retired 'sm-search'"

    soul_or_skills_changed = any(
        p == "modules/hermes/SOUL.md" or p.startswith("skills-core/") for p in changed
    )
    if soul_or_skills_changed and os.environ.get("SKIP_SOUL_TEST_SYNC", "0") != "1":
        sync_targets = {"tests/test_harness_evals.py", "tests/golden_cases.json"}
        if not any(p in sync_targets for p in changed):
            return (
                False,
                "modules/hermes/SOUL.md or skills-core/ changed without updating "
                "tests/test_harness_evals.py (or tests/golden_cases.json)",
            )
    return True, "SOUL.md / skills-core invariants and test sync verified"


def _check_plugin_parity(repo: Path) -> tuple[bool, str]:
    plugins_dir = repo / "modules" / "hermes" / "plugins"
    hermes_nix = repo / "modules" / "hermes.nix"
    arch_md = repo / "ARCHITECTURE.md"
    check_sh = repo / "scripts" / "check.sh"
    ci_yml = repo / ".github" / "workflows" / "ci.yml"

    required = [plugins_dir, hermes_nix, arch_md, check_sh, ci_yml]
    if not all(p.exists() for p in required):
        return True, "SKIP plugin-parity (repo layout subset)"

    disk_plugins = sorted(p.name for p in plugins_dir.iterdir() if p.is_dir())

    nix_text = hermes_nix.read_text(encoding="utf-8")
    m_enabled = re.search(
        r"plugins:\s*\n\s*enabled:\s*\n((?:\s*-\s*[A-Za-z0-9_-]+\s*\n)+)",
        nix_text,
    )
    if not m_enabled:
        return False, "plugins.enabled block missing in modules/hermes.nix"
    enabled_plugins = sorted(re.findall(r"-\s*([A-Za-z0-9_-]+)", m_enabled.group(1)))
    if enabled_plugins != disk_plugins:
        return False, f"modules/hermes.nix enabled plugins {enabled_plugins} != disk {disk_plugins}"

    arch_text = arch_md.read_text(encoding="utf-8")
    m_keep = re.search(r"Keep plugins \((\d+)\):", arch_text)
    if not m_keep or int(m_keep.group(1)) != len(disk_plugins):
        return False, f"ARCHITECTURE.md Keep plugins count does not match {len(disk_plugins)}"

    check_text = check_sh.read_text(encoding="utf-8")
    ci_text = ci_yml.read_text(encoding="utf-8")
    for name in disk_plugins:
        rel = f"modules/hermes/plugins/{name}"
        if rel not in check_text:
            return False, f"{rel} missing from scripts/check.sh"
        if rel not in ci_text:
            return False, f"{rel} missing from .github/workflows/ci.yml"

    return True, f"Plugin parity verified across {len(disk_plugins)} plugin(s)"


def _check_tier1_hygiene(repo: Path, base: str, head: str) -> tuple[bool, str]:
    diff_out = _git(repo, "diff", "-U0", f"{base}...{head}").stdout
    if not diff_out.strip():
        return True, "No diff lines to scan for Tier 1 leaks"

    secret_markers = (
        ("tskey" + "-auth-"),
        ("AGE-SECRET" + "-KEY-"),
        ("BEGIN OPENSSH " + "PRIVATE KEY"),
        ("sk-or-" + "v1-"),
        ("gh" + "p_"),
    )
    net_re = re.compile(
        r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}"
        r"|100\.(?:6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]+\.[0-9]+"
        r"|192\.168\.[0-9]+\.[0-9]+"
    )

    current_file = ""
    findings: list[str] = []
    for line in diff_out.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:]
            continue
        if line.startswith("+++ ") or not line.startswith("+"):
            continue
        if (
            current_file.startswith("secrets/")
            or current_file in {"scripts/check.sh", "scripts/review-diff.sh", "scripts/review_diff.py"}
            or current_file.endswith(".lock")
        ):
            continue
        added = line[1:]
        for marker in secret_markers:
            if marker in added:
                findings.append(f"{current_file}: matched secret marker '{marker}'")
        if "allow-net-id" not in added and "100.64.0.0/10" not in added:
            m_net = net_re.search(added)
            if m_net:
                findings.append(f"{current_file}: matched Tier-1 network identifier '{m_net.group(0)}'")

    if findings:
        return False, "Tier 1 leak(s) in added diff lines: " + "; ".join(findings[:5])
    return True, "No Tier 1 secrets or network identifiers in added diff lines"


def _load_trusted_redactor_gate(repo: Path, base: str) -> Any:
    base_proc = _git(repo, "show", f"{base}:scripts/wsl/redactor_gate.py", check=False)
    if base_proc.returncode == 0 and base_proc.stdout.strip():
        ns: dict[str, Any] = {"__name__": "redactor_gate_base"}
        exec(compile(base_proc.stdout, f"{base}:scripts/wsl/redactor_gate.py", "exec"), ns)  # noqa: S102
        return ns["scan_diff_for_redactor_corruption"]

    script_dir = os.environ.get("REVIEW_DIFF_SCRIPT_DIR", "").strip()
    if not script_dir:
        raise RuntimeError("REVIEW_DIFF_SCRIPT_DIR is unset; cannot locate trusted redactor_gate.py")
    gate_path = (Path(script_dir) / "wsl" / "redactor_gate.py").resolve()
    if not gate_path.is_file():
        raise RuntimeError(f"Missing trusted redactor gate module: {gate_path}")
    spec = importlib.util.spec_from_file_location("redactor_gate", gate_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load redactor gate module: {gate_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.scan_diff_for_redactor_corruption


def _check_redactor_corruption(repo: Path, base: str, head: str) -> tuple[bool, str]:
    diff_out = _git(repo, "diff", "-U0", f"{base}...{head}").stdout
    if not diff_out.strip():
        return True, "No diff lines to scan for redactor/truncation corruption"

    try:
        scanner = _load_trusted_redactor_gate(repo, base)
    except Exception as exc:
        return False, str(exc)

    findings = scanner(diff_out)
    if findings:
        return False, "Redactor/truncation corruption in added diff lines: " + "; ".join(findings[:5])
    return True, "No redactor/truncation corruption in added diff lines"


def _check_new_scripts_have_tests(repo: Path, base: str, head: str) -> tuple[bool, str]:
    added = _changed_files(repo, base, head, diff_filter="A")
    new_py_scripts = [p for p in added if p.startswith("scripts/") and p.endswith(".py")]
    if not new_py_scripts:
        return True, "No newly added scripts/*.py files"

    tests_dir = repo / "tests"
    test_corpus = ""
    if tests_dir.is_dir():
        parts = [
            p.read_text(encoding="utf-8", errors="replace")
            for p in sorted(tests_dir.rglob("*"))
            if p.is_file()
        ]
        test_corpus = "\n".join(parts)

    missing = [p for p in new_py_scripts if Path(p).name not in test_corpus]
    if missing:
        return False, f"Newly added script(s) lack test references in tests/: {missing}"
    return True, f"All {len(new_py_scripts)} new scripts/*.py referenced in tests/"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="review-diff.sh",
        description="Deterministic cross-file PR diff review and fresh-context prompt generator.",
    )
    parser.add_argument("--base", default=None, help="Base git ref (default: origin/main or main)")
    parser.add_argument("--head", default="HEAD", help="Head git ref (default: HEAD)")
    parser.add_argument("--repo", default=None, help="Git repository root (default: current repo)")
    parser.add_argument(
        "--print-review-prompt",
        action="store_true",
        help="Print decoupled fresh-context semantic review prompt + diff and exit 0.",
    )
    parser.add_argument(
        "--semantic",
        action="store_true",
        help="Run read-only fresh-context semantic diff review via OpenAI-compatible chat/completions.",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("REVIEW_BASE_URL", DEFAULT_BASE_URL),
        help=f"OpenAI-compatible API base URL (default: {DEFAULT_BASE_URL}).",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("REVIEW_MODEL", DEFAULT_MODEL),
        help=f"Reviewer model identifier (default: {DEFAULT_MODEL}).",
    )
    parser.add_argument(
        "--fallback-models",
        default=os.environ.get("REVIEW_FALLBACK_MODELS", ",".join(DEFAULT_FALLBACK_MODELS)),
        help=(
            "Comma-separated fallback models tried on transient HTTP 429/502/503/504 errors "
            f"(default: {','.join(DEFAULT_FALLBACK_MODELS)}; pass '' to disable)."
        ),
    )
    parser.add_argument(
        "--escalation-model",
        default=os.environ.get("REVIEW_ESCALATION_MODEL", DEFAULT_ESCALATION_MODEL),
        help=(
            "Stronger reasoning model invoked for a second pass when the primary reviewer "
            f"returns NEEDS-HUMAN or medium-confidence VIOLATION (default: {DEFAULT_ESCALATION_MODEL}; "
            "pass '' to disable)."
        ),
    )
    parser.add_argument(
        "--api-key-env",
        default=DEFAULT_API_KEY_ENV,
        help=f"Env var holding Bearer API key (default: {DEFAULT_API_KEY_ENV}).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=60.0,
        help="HTTP timeout in seconds for --semantic (default: 60.0).",
    )
    parser.add_argument(
        "--allow-missing-credentials",
        action="store_true",
        default=os.environ.get("REVIEW_ALLOW_MISSING_CREDENTIALS", "") == "1",
        help="Skip --semantic with exit 0 instead of failing closed when credentials are absent.",
    )
    parser.add_argument(
        "--format",
        choices=["text", "json"],
        default="text",
        dest="output_format",
        help="Output format for --semantic: 'text' (human-readable, default) or 'json' (structured findings).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Backward-compatible alias for --format json.",
    )
    parser.add_argument(
        "--emit-remediation",
        default=None,
        metavar="PATH",
        help="Write structured bounce-back remediation JSON to PATH when --semantic returns VIOLATION (no-op on PASS/NEEDS-HUMAN/SKIP). Requires --semantic.",
    )
    args = parser.parse_args(argv)

    if args.emit_remediation and not args.semantic:
        print("[review-diff] FAIL setup: --emit-remediation requires --semantic", file=sys.stderr)
        return 1

    try:
        repo = _resolve_repo(args.repo)
        base = _resolve_base(repo, args.base)
        if not _ref_exists(repo, args.head):
            raise RuntimeError(f"Head git ref not found: {args.head}")
    except Exception as exc:
        print(f"[review-diff] FAIL setup: {exc}", file=sys.stderr)
        return 1

    if args.print_review_prompt:
        return _print_review_prompt(repo, base, args.head)

    if args.semantic:
        output_format = "json" if (args.as_json or args.output_format == "json") else "text"
        return _run_semantic_review(
            repo,
            base,
            args.head,
            base_url=args.base_url,
            model=args.model,
            fallback_models=tuple(m.strip() for m in args.fallback_models.split(",") if m.strip()),
            escalation_model=args.escalation_model,
            api_key_env=args.api_key_env,
            timeout=args.timeout,
            allow_missing_credentials=args.allow_missing_credentials,
            output_format=output_format,
            emit_remediation=Path(args.emit_remediation) if args.emit_remediation else None,
        )

    changed = _changed_files(repo, base, args.head)
    touches = _detect_constitution_touches(repo, base, args.head, changed)
    if touches:
        desc = ", ".join(
            f"{t['path']} (Tier {t['tier']}: {t['classification']})" for t in touches
        )
        print(f"[review-diff] INFO constitution-guard: {desc}")
    checks = [
        ("adr-numbering", _check_adr_numbering(repo, base, args.head)),
        ("systemd-unit-coverage", _check_systemd_unit_coverage(repo, base, args.head)),
        ("soul-skills-sync", _check_soul_and_skills_sync(repo, base, args.head, changed)),
        ("plugin-parity", _check_plugin_parity(repo)),
        ("tier1-hygiene", _check_tier1_hygiene(repo, base, args.head)),
        ("redactor-gate", _check_redactor_corruption(repo, base, args.head)),
        ("new-scripts-tests", _check_new_scripts_have_tests(repo, base, args.head)),
    ]

    failed = 0
    for name, (ok, msg) in checks:
        status = "PASS" if ok else "FAIL"
        print(f"[review-diff] {status} {name}: {msg}")
        if not ok:
            failed += 1

    if failed:
        print(f"[review-diff] FAILED ({failed} check(s) failed for {base}...{args.head})", file=sys.stderr)
        return 1
    print(f"[review-diff] ALL CHECKS PASSED ({base}...{args.head})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
