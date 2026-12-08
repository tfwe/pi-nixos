#!/usr/bin/env bash
set -euo pipefail

exec python3 - "$@" <<'PY'
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path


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


def _print_review_prompt(repo: Path, base: str, head: str) -> int:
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

    print("# Fresh-Context Read-Only Semantic Diff Review")
    print(f"Repo: {repo}")
    print(f"Range: {base}...{head}")
    print("\n## Review Checklist")
    for item in checklist:
        print(item)
    print("\n## Changed Files")
    if changed:
        for path in changed:
            print(f"- {path}")
    else:
        print("(none)")
    print("\n## Diff Stat")
    print(stat or "(empty diff)")
    print("\n## Full Diff")
    print(diff.rstrip() if diff.strip() else "(empty diff)")
    return 0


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

    check_sh = repo / "scripts" / "check.sh"
    if not check_sh.is_file():
        return False, f"scripts/check.sh missing while modules/*.nix defines units: {units}"
    check_text = check_sh.read_text(encoding="utf-8")
    missing = [u for u in units if u not in check_text]
    if missing:
        return (
            False,
            f"Systemd unit(s) added/edited in modules/*.nix lack coverage in scripts/check.sh: {missing}",
        )
    return True, f"All {len(units)} added/edited systemd unit(s) referenced in scripts/check.sh: {units}"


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
    args = parser.parse_args(argv)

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

    changed = _changed_files(repo, base, args.head)
    checks = [
        ("adr-numbering", _check_adr_numbering(repo)),
        ("systemd-unit-coverage", _check_systemd_unit_coverage(repo, base, args.head)),
        ("soul-skills-sync", _check_soul_and_skills_sync(repo, base, args.head, changed)),
        ("plugin-parity", _check_plugin_parity(repo)),
        ("tier1-hygiene", _check_tier1_hygiene(repo, base, args.head)),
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
