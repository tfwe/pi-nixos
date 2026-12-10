#!/usr/bin/env bash
set -euo pipefail

REVIEW_DIFF_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export REVIEW_DIFF_SCRIPT_DIR
exec python3 - "$@" <<'PY'
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "google/gemma-4-31b-it:free"
DEFAULT_FALLBACK_MODELS: tuple[str, ...] = (
    "anthropic/claude-haiku-5.5",
)
RETRYABLE_HTTP_CODES: frozenset[int] = frozenset({429, 502, 503, 504})


class _RetryableReviewerError(RuntimeError):
    """Raised for transient upstream HTTP errors (429/502/503/504) that warrant model fallback."""
DEFAULT_API_KEY_ENV = "OPENROUTER_API_KEY"

SEMANTIC_SYSTEM_PROMPT = """You are a strict, read-only fresh-context code reviewer for pi-nixos.
You have no write tools and no access to decrypted secrets.
Evaluate ONLY the provided git diff against the 5-point Review Checklist.
Unified diff polarity rules:
- Lines starting with '-' are REMOVED by this PR and do NOT exist after the patch. Never report a removed '-' line as still present.
- Lines starting with '+' are ADDED by this PR; unchanged context lines begin with a single space.
- Do not report hypothetical failures that contradict explicit guards, tests, or removals shown in the diff.
Respond with a single JSON object (no surrounding prose) with this exact schema:
{
  "verdict": "PASS" | "CHANGES_REQUESTED",
  "summary": "1-2 sentence summary of the review",
  "findings": [
    {
      "file": "relative/path/to/file",
      "line": 42,
      "severity": "error" | "warning",
      "message": "concise actionable finding",
      "rule": "optional short rule/invariant identifier",
      "checklist_item": "optional checklist item number (1-5) the finding violates",
      "remediation": "concrete copy-pasteable fix action a coding agent can apply"
    }
  ]
}
"rule", "checklist_item", and "remediation" are optional but should be filled whenever applicable; every error-level finding MUST include a concrete "remediation" fix action.
Use "CHANGES_REQUESTED" if any error-level cross-file inconsistency (including wrong ADR IDs or mismatched identifiers anywhere in the diff, even in docstrings/comments), systemd/security boundary issue, Tier 1 leak, missing ADR/ratchet, or missing test coverage is found. Reserve "warning" strictly for optional wording/style nits or scope explicitly deferred in the ADR—never downgrade factual mismatches to "warning" or pass because a defect is easy to fix later. Otherwise use "PASS" with an empty findings list (or warning-only notes)."""


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _resolve_repo(repo_arg: str | None) -> Path:
    if repo_arg:
        return Path(repo_arg).resolve()
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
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


def _build_review_prompt(repo: Path, base: str, head: str) -> str:
    changed = _changed_files(repo, base, head)
    stat = _git(repo, "diff", "--stat", f"{base}...{head}").stdout.strip()
    diff = _git(repo, "diff", f"{base}...{head}").stdout

    checklist = [
        "1. Cross-file consistency: Nix units/paths, scripts/check.sh ratchets, CI workflow, docs, and tests agree.",
        "2. Systemd & security boundaries: User/Group, UMask, ProtectSystem/ProtectHome/PrivateTmp, tmpfiles, ordering.",
        "3. SOPS Tier 1 hygiene: zero plaintext secrets, Tailscale/private IPs, MACs, or personal PII in tracked files.",
        "4. ADR parity: any fixed failure mode or new invariant has a monotonic D-NN ADR in ARCHITECTURE.md and a check.sh ratchet.",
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
        "## Changed Files",
    ]
    if changed:
        lines.extend(f"- {path}" for path in changed)
    else:
        lines.append("(none)")
    lines.extend(
        [
            "",
            "## Diff Stat",
            stat or "(empty diff)",
            "",
            "## Full Diff",
            diff.rstrip() if diff.strip() else "(empty diff)",
        ]
    )
    return "\n".join(lines)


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
    empty findings. Optional fields (rule, checklist_item, remediation) are
    preserved only when non-empty; severity defaults to "error" and non-numeric
    line values normalize to None.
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
        finding: dict[str, Any] = {
            "file": fpath,
            "line": line,
            "severity": severity,
            "message": message,
        }
        for key in ("rule", "checklist_item", "remediation"):
            value = str(item.get(key) or "").strip()
            if value:
                finding[key] = value
        return finding
    text = str(item).strip()
    if not text:
        return None
    return {"file": "<unknown>", "line": None, "severity": "error", "message": text}


def _format_finding(finding: dict[str, Any]) -> str:
    fpath = str(finding.get("file") or "<unknown>")
    line = finding.get("line")
    loc = f"{fpath}:{line}" if line is not None else fpath
    sev = str(finding.get("severity") or "error")
    msg = str(finding.get("message") or "")
    return f"{loc}: [{sev}] {msg}".strip()


def _parse_semantic_verdict(raw_content: str) -> dict[str, Any]:
    cleaned = _strip_json_fences(raw_content)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Reviewer returned non-JSON response: {exc}") from exc

    if not isinstance(parsed, dict):
        raise RuntimeError("Reviewer JSON response must be an object")

    verdict = str(parsed.get("verdict") or "").strip().upper()
    if verdict not in {"PASS", "CHANGES_REQUESTED"}:
        raise RuntimeError(f"Invalid reviewer verdict {verdict!r}; expected PASS or CHANGES_REQUESTED")

    summary = str(parsed.get("summary") or "").strip()
    raw_findings = parsed.get("findings")
    if raw_findings is None:
        raw_findings = []
    if not isinstance(raw_findings, list):
        raise RuntimeError("Reviewer JSON 'findings' must be a list")

    findings: list[dict[str, Any]] = []
    for item in raw_findings:
        normalized = _normalize_finding(item)
        if normalized is not None:
            findings.append(normalized)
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
) -> dict[str, Any]:
    endpoint = f"{base_url.rstrip('/')}/chat/completions"
    payload = {
        "model": model,
        "temperature": 0.0,
        "messages": [
            {"role": "system", "content": SEMANTIC_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
    }
    req = urllib.request.Request(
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
        with urllib.request.urlopen(req, timeout=timeout) as resp:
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
        return _parse_semantic_verdict(content)
    except (ValueError, RuntimeError) as exc:
        raise _RetryableReviewerError(f"Unparseable reviewer JSON (model={model}): {exc}") from exc


RETRY_POLICY: dict[str, Any] = {
    "max_auto_remediation_retries": 1,
    "on_exhausted": "escalate to human review; no further auto-retries",
}


def _write_remediation(path: Path, result: dict[str, Any]) -> None:
    """Write the deterministic bounce-back remediation JSON (CHANGES_REQUESTED only)."""
    payload = {
        "verdict": result["verdict"],
        "summary": result["summary"],
        "retry_policy": RETRY_POLICY,
        "findings": result["findings"],
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _run_semantic_review(
    repo: Path,
    base: str,
    head: str,
    *,
    base_url: str,
    model: str,
    fallback_models: tuple[str, ...] = DEFAULT_FALLBACK_MODELS,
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
    if not changed and not diff_text.strip():
        result: dict[str, Any] = {
            "verdict": "PASS",
            "summary": "Empty diff; nothing to review.",
            "findings": [],
        }
    else:
        prompt = _build_review_prompt(repo, base, head)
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

    if as_json:
        print(json.dumps(result, indent=2))
    else:
        verdict = result["verdict"]
        summary = result["summary"] or "(no summary)"
        print(f"[review-diff] semantic {verdict}: {summary}")
        for finding in result["findings"]:
            print(f"  - {_format_finding(finding)}")

    if emit_remediation is not None and result["verdict"] == "CHANGES_REQUESTED":
        _write_remediation(emit_remediation, result)
        if not as_json:
            print(f"[review-diff] remediation written to {emit_remediation} ({len(result['findings'])} finding(s))")

    return 0 if result["verdict"] == "PASS" else 1


def _check_adr_numbering(repo: Path) -> tuple[bool, str]:
    arch = repo / "ARCHITECTURE.md"
    if not arch.is_file():
        return True, "SKIP adr-numbering (ARCHITECTURE.md absent)"
    text = arch.read_text(encoding="utf-8")
    nums = [int(m) for m in re.findall(r"^\|\s*\*\*D-(\d+)\*\*\s*\|", text, re.MULTILINE)]
    if not nums:
        return False, "No '| **D-NN** |' ADR rows found in ARCHITECTURE.md"
    expected = list(range(1, len(nums) + 1))
    if nums != expected:
        return False, f"ADR numbering in ARCHITECTURE.md is not monotonic 1..{len(nums)}: got {nums}"
    return True, f"ADR numbering monotonic D-01..D-{nums[-1]:02d} ({len(nums)} rows)"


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
            or current_file in {"scripts/check.sh", "scripts/review-diff.sh"}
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
        help="Write structured bounce-back remediation JSON to PATH when --semantic returns CHANGES_REQUESTED (no-op on PASS/SKIP). Requires --semantic.",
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
            api_key_env=args.api_key_env,
            timeout=args.timeout,
            allow_missing_credentials=args.allow_missing_credentials,
            output_format=output_format,
            emit_remediation=Path(args.emit_remediation) if args.emit_remediation else None,
        )

    changed = _changed_files(repo, base, args.head)
    checks = [
        ("adr-numbering", _check_adr_numbering(repo)),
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
PY
