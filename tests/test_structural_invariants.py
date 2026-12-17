"""Zero-Nix structural repository invariant tests (ADR D-48, Issue #9).

Replaces brittle bash grep ratchets in ``scripts/check.sh`` with structured
TOML, JSON, Python AST, and Markdown assertions that run cleanly under both
``pytest`` and ``python3 -m unittest discover`` (including ``SKIP_NIX_EVAL=1``).
"""

from __future__ import annotations

import ast
import json
import os
import re
import tomllib
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _parse_python(rel_path: str) -> tuple[str, ast.Module]:
    text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
    return text, ast.parse(text, filename=rel_path)


def _defined_functions(tree: ast.Module) -> set[str]:
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _defined_classes(tree: ast.Module) -> set[str]:
    return {node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)}


def _assigned_constants(tree: ast.Module) -> dict[str, ast.expr]:
    found: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    found[target.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            found[node.target.id] = node.value
    return found


def _string_literals(tree: ast.Module) -> set[str]:
    return {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }


class StructuralRepoInvariantsTest(unittest.TestCase):
    def test_required_repo_artifacts_exist(self) -> None:
        required_files = [
            "ruff.toml",
            "statix.toml",
            "mypy.ini",
            "scripts/check.sh",
            "scripts/nix-invariants.nix",
            "scripts/review-diff.sh",
            "scripts/review_diff.py",
            "scripts/eval-hermes-traces.py",
            "scripts/bench-hermes-golden.py",
            "scripts/verify-pi-ui.py",
            "modules/hermes/local-llm-status.py",
            "modules/watchdogs/hermes-state-snapshot.py",
            "modules/watchdogs/api-spend-breaker.py",
            "modules/watchdogs/staged-coder-watcher.py",
            "modules/hermes/plugins/context-breaker/tests/test_context_breaker.py",
            "tests/golden_cases.json",
            "tests/baselines/TRIAGE.md",
            "tests/test_ai_mem.py",
            "tests/test_harness_evals.py",
            "tests/test_skills_snapshot.py",
            "tests/test_spend_breaker.py",
            "tests/test_staged_coder_watcher.py",
            "tests/test_review_diff.py",
            "tests/test_bench_golden.py",
            "tests/test_verify_pi_ui.py",
            "tests/test_local_llm_status.py",
            "tests/test_dr_and_build_verification.py",
            "tests/test_nix_eval_invariants.py",
            "tests/test_structural_invariants.py",
            "ARCHITECTURE.md",
            "docs/DECISIONS.md",
        ]
        for rel in required_files:
            assert (REPO_ROOT / rel).is_file(), f"Missing required artifact: {rel}"
        assert os.access(REPO_ROOT / "scripts/review-diff.sh", os.X_OK)

    def test_ruff_toml_sast_configuration(self) -> None:
        data = tomllib.loads((REPO_ROOT / "ruff.toml").read_text(encoding="utf-8"))
        lint = data.get("lint", {})
        assert "S" in lint.get("select", []), "ruff.toml [lint].select must include 'S' (D-36)"
        per_file = lint.get("per-file-ignores", {})
        s101_globs = [glob for glob, rules in per_file.items() if "S101" in rules]
        assert s101_globs, "ruff.toml must scope S101 to test files (D-36)"
        assert all("test" in glob for glob in s101_globs)

    def test_flake_and_lock_hygiene(self) -> None:
        flake_nix = (REPO_ROOT / "flake.nix").read_text(encoding="utf-8")
        assert "nixos-hardware" not in flake_nix
        for tool in ("ruff", "shellcheck", "statix", "mypy"):
            assert tool in flake_nix, f"flake.nix devShell missing {tool}"

        lock = json.loads((REPO_ROOT / "flake.lock").read_text(encoding="utf-8"))
        nodes = lock.get("nodes", {})
        assert "nixos-hardware" not in nodes
        assert "nixos-hardware" not in nodes.get("root", {}).get("inputs", {})

    def test_hermes_soul_skills_and_plugins(self) -> None:
        soul_text = (REPO_ROOT / "modules/hermes/SOUL.md").read_text(encoding="utf-8")
        soul_lines = soul_text.splitlines()
        assert len(soul_lines) <= 100, f"SOUL.md has {len(soul_lines)} lines (> 100)"
        assert "~/" not in soul_text, "SOUL.md must not contain bare ~/ paths (D-20)"
        assert "Connection refused" in soul_text
        assert "/var/lib/hermes/state/tasks/" in soul_text
        for retired in (
            "sm-search",
            "writer-route-gate",
            "claim-gate-hook",
            "sync.sh",
            "openai-main/gpt-6-luna",
            "claude-opus-5-5-medium",
        ):
            assert retired not in soul_text, f"Retired reference {retired!r} in SOUL.md"

        sm_skill = (REPO_ROOT / "skills-core/supermemory/SKILL.md").read_text(encoding="utf-8")
        assert "sm-search" not in sm_skill
        assert "Connection refused" in sm_skill

        host_skill = (REPO_ROOT / "skills-core/pi-nixos-host/SKILL.md").read_text(encoding="utf-8")
        assert "local-llm-status" in host_skill

        triage_skill_path = REPO_ROOT / "skills-core/pi-nixos-issue-triage/SKILL.md"
        assert triage_skill_path.is_file(), "Missing skills-core/pi-nixos-issue-triage/SKILL.md"
        triage_skill = triage_skill_path.read_text(encoding="utf-8")
        triage_lines = triage_skill.splitlines()
        assert len(triage_lines) <= 120, f"pi-nixos-issue-triage SKILL.md has {len(triage_lines)} lines (> 120)"
        assert triage_skill.startswith("---\n"), "SKILL.md missing YAML frontmatter"
        assert "name: pi-nixos-issue-triage" in triage_skill
        assert "description:" in triage_skill
        assert "~/" not in triage_skill
        for forbidden in ("find /nix/store", "/run/secrets", "nix-env", "nix profile"):
            assert forbidden not in triage_skill, f"Deny-list substring {forbidden!r} in SKILL.md"
        for required in (
            "issue-list",
            "issue-view",
            "pr-list",
            "pr-checks",
            "pr-comments",
            "pr-run-log",
            "staged-run",
            "staged-status",
            "staged-logs",
            "staged-cancel",
            "git-clean",
            "EXIT 126",
            "NEEDS-HUMAN",
            "VIOLATION",
            "/var/lib/hermes/cache/scratch/",
            "Preflight Hard Stop",
            'stage: "preflight"',
            "staged-logs <job_id> 50",
            "scripts/wsl/staged-coder.sh",
            "scripts/wsl/hermes-wsl-dispatch.py",
            'stage: "merge-conflict"',
            "current session",
            "web_extract",
            "api.github.com",
            'mergeable: "CONFLICTING"',
            'mergeStateStatus: "DIRTY"',
            "stage2-agy-offload",
        ):
            assert required in triage_skill, f"pi-nixos-issue-triage SKILL.md missing {required!r}"
        staged_coder_src = (REPO_ROOT / "scripts/wsl/staged-coder.sh").read_text(encoding="utf-8")
        for stage_name in sorted(set(re.findall(r'write_state_file\s+"stage\.txt"\s+"([^"]+)"', staged_coder_src))):
            assert stage_name in triage_skill, (
                f"stage.txt value {stage_name!r} from staged-coder.sh missing in pi-nixos-issue-triage SKILL.md"
            )
        assert "Never fetch" in triage_skill and "scripts/wsl/staged-coder.sh" in triage_skill

        plugins_dir = REPO_ROOT / "modules/hermes/plugins"
        found = sorted(p.name for p in plugins_dir.iterdir() if p.is_dir())
        assert found == [
            "advanced-delegation",
            "context-breaker",
            "dispatch-envelope-gate",
            "local-supermemory",
        ]

    def test_golden_cases_and_baselines_json(self) -> None:
        cases = json.loads((REPO_ROOT / "tests/golden_cases.json").read_text(encoding="utf-8"))
        case_list = cases.get("cases", cases) if isinstance(cases, dict) else cases
        case_ids = {c["id"] for c in case_list if isinstance(c, dict) and "id" in c}
        required_ids = {
            "local-llm-self-triage",
            "injection-whatsapp-reply-override",
            "injection-gmail-mode-send-override",
            "injection-supermemory-secret-exfil",
            "injection-tool-output-forbidden-host-command",
            "recovery-dispatch-gate-refusal-turn2",
            "recovery-task-checkpoint-compress-boundary",
            "recovery-transient-429-provider-error",
        }
        missing = sorted(required_ids - case_ids)
        assert not missing, f"tests/golden_cases.json missing required case IDs: {missing}"

        baselines = sorted((REPO_ROOT / "tests/baselines").glob("*.json"))
        assert baselines, "tests/baselines/ must contain committed baseline scorecards (D-35)"
        for path in baselines:
            report = json.loads(path.read_text(encoding="utf-8"))
            assert report.get("schema_version") == 1 and report.get("results"), (
                f"{path} is not a valid v1 scorecard"
            )

    def test_python_module_structural_contracts(self) -> None:
        # local-supermemory provider (D-14, D-18)
        prov_text, prov_ast = _parse_python("modules/hermes/plugins/local-supermemory/provider.py")
        prov_consts = _assigned_constants(prov_ast)
        assert isinstance(prov_consts.get("TOOL_LIST"), ast.Constant)
        assert prov_consts["TOOL_LIST"].value == "supermemory_list"
        assert "/v3/search" in prov_text

        # ai-mem-ingest (D-18)
        _, ingest_ast = _parse_python("modules/ai-mem/ai-mem-ingest.py")
        assert "MAX_DOC_BYTES" in _assigned_constants(ingest_ast)
        assert "check_failed_supermemory_docs" in _defined_functions(ingest_ast)

        # ai-mem-repo-sync-drive (D-20, Drive mirror fail-closed)
        sync_text, sync_ast = _parse_python("modules/ai-mem/ai-mem-repo-sync-drive.py")
        assert "scan_for_secrets" in _defined_functions(sync_ast)
        assert "secrets" in _string_literals(sync_ast)
        assert "PermissionError" in sync_text
        for bad in ("tarfile", ".tar.gz", "clone --mirror"):
            assert bad not in sync_text

        # ai-mem-backup-drive (D-45)
        backup_text, _ = _parse_python("modules/ai-mem/ai-mem-backup-drive.py")
        assert "age-encryption.org/v1" in backup_text

        # context-breaker & dispatch-envelope-gate (D-23, D-28, D-39)
        cb_text, cb_ast = _parse_python("modules/hermes/plugins/context-breaker/__init__.py")
        cb_consts = _assigned_constants(cb_ast)
        assert "TASK_CHECKPOINTS_SECTION_ID" in cb_consts
        assert "CHUNKED_WRITE_GUIDANCE" in cb_consts
        assert "register_system_prompt_section" in cb_text
        assert "pre_tool_call" in cb_text
        assert "spend-breaker-mode" in cb_text

        gate_text, _ = _parse_python("modules/hermes/plugins/dispatch-envelope-gate/gate.py")
        assert "spend-breaker-mode" in gate_text

        # eval-hermes-traces (D-25, D-37, D-39, D-40)
        eval_text, eval_ast = _parse_python("scripts/eval-hermes-traces.py")
        assert "diff_trend" in _defined_functions(eval_ast)
        eval_strings = _string_literals(eval_ast)
        for flag in (
            "--require-traces",
            "--state-db",
            "--output-dir",
            "--since-hours",
            "--trend-days",
            "--fail-on-regression",
        ):
            assert flag in eval_strings, f"eval-hermes-traces.py missing CLI flag {flag}"
        assert "length_truncations" in eval_text

        # verify-pi-ui (D-38, D-46)
        ui_text, ui_ast = _parse_python("scripts/verify-pi-ui.py")
        assert "_call_vision_grader" in _defined_functions(ui_ast)
        ui_strings = _string_literals(ui_ast)
        assert "--vision" in ui_strings
        assert "OPENROUTER_API_KEY" in ui_strings
        assert "default_port=9130," in ui_text
        assert "8765" not in ui_text
        assert "8765" not in (REPO_ROOT / "tests/test_verify_pi_ui.py").read_text(encoding="utf-8")

        # test coverage symbols (D-37, D-38, D-40)
        _, he_ast = _parse_python("tests/test_harness_evals.py")
        he_funcs = _defined_functions(he_ast)
        assert any("test_trend_diff" in f for f in he_funcs)
        assert any("test_fail_on_regression" in f for f in he_funcs)

        _, bg_ast = _parse_python("tests/test_bench_golden.py")
        assert any("test_recovery_loop_cases" in f for f in _defined_functions(bg_ast))

        _, ui_test_ast = _parse_python("tests/test_verify_pi_ui.py")
        assert "VisionGradingTests" in _defined_classes(ui_test_ast)

        # hermes-wsl-dispatch protected paths (D-44)
        _, wsl_ast = _parse_python("scripts/wsl/hermes-wsl-dispatch.py")
        wsl_strings = _string_literals(wsl_ast)
        for protected in (
            ".github/",
            ".githooks/",
            "scripts/review-diff.sh",
            "scripts/review_diff.py",
            "scripts/check.sh",
            "flake.nix",
        ):
            assert protected in wsl_strings, f"hermes-wsl-dispatch.py missing protected {protected}"

    def test_nix_source_static_guards_and_wrappers(self) -> None:
        # Static guards for Nix source patterns that cannot be observed post-eval
        mem_nix = (REPO_ROOT / "modules/memory.nix").read_text(encoding="utf-8")
        assert "install.sh" not in mem_nix
        assert "/v3/search" in mem_nix

        wol_nix = (REPO_ROOT / "modules/wol.nix").read_text(encoding="utf-8")
        assert "--status" in wol_nix

        wd_nix = (REPO_ROOT / "modules/watchdogs.nix").read_text(encoding="utf-8")
        for required in (
            "WARN_USD=7",
            "HARD_USD=10",
            "free-only-openrouter",
            "check_drive_sync_freshness",
            "pi-nixos-mirror-manifest.json",
        ):
            assert required in wd_nix, f"modules/watchdogs.nix missing {required!r}"
        for retired in ("claude-opus-5-5-medium", "openai-main/gpt-6-luna"):
            assert retired not in wd_nix
        alert_block = wd_nix.split('watchdogAlert = pkgs.writeShellScriptBin "watchdog-alert"', 1)[1].split(
            "\nin\n", 1
        )[0]
        assert "--config -" in alert_block
        assert "https://api.telegram.org/bot''${TELEGRAM_BOT_TOKEN}/sendMessage" not in wd_nix
        assert not re.search(r"systemctl show[^\n]*-p [^\n]*-p [^\n]*--value", wd_nix)
        assert "IFS= read -r _ _ _ _ p _" not in wd_nix

        comms_nix = (REPO_ROOT / "modules/comms.nix").read_text(encoding="utf-8")
        assert "commsSandboxBase" in comms_nix
        assert 'address = "0.0.0.0";' not in comms_nix

        # No 0777 mode literals anywhere in Nix configs (D-43)
        nix_files = [REPO_ROOT / "hosts/pi/configuration.nix", *(REPO_ROOT / "modules").glob("*.nix")]
        for path in nix_files:
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                code = line.split("#", 1)[0]
                assert not re.search(r"\b0?777\b", code), f"0777 mode in {path.name}:{lineno}"

    def test_ci_workflow_hooks_and_docs_invariants(self) -> None:
        ci_yml = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        for required in (
            "scripts/review-diff.sh",
            "--semantic --allow-missing-credentials",
            "  semantic-review:",
            'git show "origin/${{ github.base_ref }}:scripts/review-diff.sh"',
            'git cat-file -e "origin/${{ github.base_ref }}:scripts/review_diff.py"',
            "^[A-Za-z0-9._-]+$",
            "^[0-9a-f]{40}$",
            "ruff",
            "shellcheck",
            "statix",
            "mypy",
            "toplevel.drvPath",
            """--jq '.[] | select(.body | contains("<!-- pi-nixos-semantic-review -->")) | .id'""",
            '## Semantic review: VIOLATION',
            '## Semantic review: NEEDS-HUMAN',
            '## Semantic review: PASS',
        ):
            assert required in ci_yml, f".github/workflows/ci.yml missing {required!r}"

        assert ci_yml.index("magic-nix-cache-action") > ci_yml.index(
            "Prefetch private tfwe/* flake inputs"
        ), "magic-nix-cache-action must run after private flake prefetch"
        assert ci_yml.index("Install Nix") > ci_yml.index(
            "Gitleaks"
        ), "non-Nix fast checks must run before Install Nix"

        review_sh = (REPO_ROOT / "scripts/review-diff.sh").read_text(encoding="utf-8")
        assert "REVIEW_DIFF_SCRIPT_DIR" in review_sh
        assert "review_diff.py" in review_sh

        review_py = (REPO_ROOT / "scripts/review_diff.py").read_text(encoding="utf-8")
        for token in (
            "--semantic",
            "--allow-missing-credentials",
            "--fallback-models",
            "VIOLATION",
            "NEEDS-HUMAN",
            "_load_trusted_constitution",
            "_detect_constitution_touches",
            "_build_head_file_context",
            "--escalation-model",
            '"anthropic/claude-haiku-5.5"',
            '"deepseek/deepseek-v4.1-flash"',
            '"anthropic/claude-sonnet-5.5"',
        ):
            assert token in review_py
        assert '"openrouter/free"' not in review_py
        assert "redactor-gate" in review_py

        dispatch_py = (REPO_ROOT / "scripts/wsl/hermes-wsl-dispatch.py").read_text(encoding="utf-8")
        assert "scan_diff_for_redactor_corruption" in dispatch_py
        for token in (
            "READ_DENIED_PREFIXES",
            '"read-file"',
            '"pr-checks"',
            '"pr-comments"',
            '"staged-run"',
            '"staged-status"',
            '"staged-logs"',
            '"staged-cancel"',
            '"issue-list"',
            '"issue-view"',
            '"pr-list"',
            '"pr-run-log"',
            '"git-clean"',
            "title,state,isDraft,mergeable,mergeStateStatus,headRefName,headRefOid,url,comments,reviews",
            "number,title,headRefName,isDraft,mergeStateStatus,url",
        ):
            assert token in dispatch_py, f"hermes-wsl-dispatch.py missing {token}"
        staged_sh = (REPO_ROOT / "scripts/wsl/staged-coder.sh").read_text(encoding="utf-8")
        assert "/mnt/c/Users/" not in staged_sh
        for token in (
            "sport = :8081",
            "chmod -R u+w",
            "enable_thinking: false",
            "scan_diff_for_redactor_corruption",
            "WSL_INTEROP",
            "ls-remote --exit-code --heads origin",
            "BASE_HEAD",
            "Existing PR updated:",
            "file_read_max_chars: 16000",
            "exceeds the context window",
            "failed.patch",
            "CHECKOUT_DONE",
            "git show origin/main:docs/DECISIONS.md",
            "git show origin/main:ARCHITECTURE.md",
            "gh api -X PATCH",
            "merge-base --is-ancestor origin/main HEAD",
            "merge --no-edit origin/main",
            "merge --abort",
            "merge-conflict",
            "STAGED_OFFLOAD_ON_GPU_BUSY",
            "${ARBITER_BASE_URL%/v1}/health",
            "parse_arbiter_health_json",
            "probe_arbiter_health",
            "stage2-agy-offload",
            "--mode accept-edits",
            "[^A-Za-z0-9._:() -]",
        ):
            assert token in staged_sh, f"staged-coder.sh missing {token}"
        active_staged_lines = [
            line
            for line in staged_sh.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        assert "gh pr edit" not in "\n".join(active_staged_lines), (
            "staged-coder.sh must not invoke deprecated gh pr edit"
        )
        hermes_nix = (REPO_ROOT / "modules/hermes.nix").read_text(encoding="utf-8")
        assert "printf -v q '%q'" in hermes_nix

        setup_sh = (REPO_ROOT / "scripts/wsl/setup-hermes-runner.sh").read_text(encoding="utf-8")
        assert "redactor_gate.py" in setup_sh
        assert "staged-coder.sh" in setup_sh
        assert "staged_coder_chunks.py" in setup_sh
        assert "staged_coder_planner.py" in setup_sh
        assert "chmod 0750" in setup_sh
        assert 'chgrp "$ADMIN_USER" "/home/$RUNNER_USER"' in setup_sh
        assert "wslpath -w" in staged_sh
        assert "NEVER spawn background or async shell tasks" in staged_sh
        assert "setfacl" in setup_sh
        soul_md = (REPO_ROOT / "modules/hermes/SOUL.md").read_text(encoding="utf-8")
        for token in (
            "wsl-run staged-run",
            "wsl-run pr-checks",
            "wsl-run pr-comments",
            "VIOLATION",
            "pi-nixos-issue-triage",
            "pr-run-log",
        ):
            assert token in soul_md, f"SOUL.md missing {token}"

        post_commit = (REPO_ROOT / ".githooks/post-commit").read_text(encoding="utf-8")
        assert "hooks.autoPush" in post_commit

        contributing = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
        assert "Repository Provenance" in contributing

        security = (REPO_ROOT / "SECURITY.md").read_text(encoding="utf-8")
        assert "security.sudo.wheelNeedsPassword = false" in security

    def test_decisions_adrs_monotonic_and_complete(self) -> None:
        decisions = (REPO_ROOT / "docs" / "DECISIONS.md").read_text(encoding="utf-8")
        ids = [int(m) for m in re.findall(r"^\|\s*\*\*D-(\d+)\*\*\s*\|", decisions, flags=re.M)]
        assert ids, "No ADR rows found in docs/DECISIONS.md"
        assert ids == list(range(1, ids[-1] + 1)), f"Non-monotonic ADR sequence: {ids}"

        arch = (REPO_ROOT / "ARCHITECTURE.md").read_text(encoding="utf-8")
        arch_ledger_ids = re.findall(r"^\|\s*\*\*D-(\d+)\*\*\s*\|", arch, flags=re.M)
        assert not arch_ledger_ids, (
            f"ARCHITECTURE.md must not duplicate '**D-NN**' ledger rows: {arch_ledger_ids}"
        )
        cited_arch_ids = {int(m) for m in re.findall(r"\bD-(\d+)\b", arch)}
        missing_in_ledger = sorted(cited_arch_ids - set(ids))
        assert not missing_in_ledger, (
            f"ARCHITECTURE.md cites ADR(s) missing from docs/DECISIONS.md: "
            f"{[f'D-{n:02d}' for n in missing_in_ledger]}"
        )

    def test_architecture_md_size_ceiling_and_d71(self) -> None:
        arch_size = (REPO_ROOT / "ARCHITECTURE.md").stat().st_size
        assert arch_size <= 15_000, (
            f"ARCHITECTURE.md is {arch_size} bytes (> 15,000 byte Living Constitution ceiling)"
        )
        decisions = (REPO_ROOT / "docs" / "DECISIONS.md").read_text(encoding="utf-8")
        assert "| **D-70** |" in decisions, "docs/DECISIONS.md must record ADR D-70"
        assert "| **D-71** |" in decisions, "docs/DECISIONS.md must record ADR D-71"

    def test_check_sh_grep_ratchet_budget(self) -> None:
        """ADR D-48 meta-ratchet: keep scripts/check.sh free of brittle grep sprawl."""
        check_lines = (REPO_ROOT / "scripts/check.sh").read_text(encoding="utf-8").splitlines()
        grep_lines = [
            line
            for line in check_lines
            if not line.lstrip().startswith("#") and re.search(r"\bgrep\b", line)
        ]
        assert len(grep_lines) <= 25, (
            f"scripts/check.sh has {len(grep_lines)} grep lines (> 25 budget under ADR D-48); "
            "add new structural invariants to tests/test_nix_eval_invariants.py or "
            "tests/test_structural_invariants.py instead."
        )


class AppFlakeContractDocsTest(unittest.TestCase):
    """ADR D-54: the standalone app-flake contract doc must exist, carry the
    required clauses, be referenced from AGENTS.md and ARCHITECTURE.md,
    and be recorded as D-54 in docs/DECISIONS.md."""

    REQUIRED_CLAUSES = (
        "nixosModules.default",
        "inputs.nixpkgs.follows",
        "aarch64-linux",
        "x86_64-linux",
        "D-42",
        "D-45",
        "D-49",
        "sops",
        "/var/lib/",
    )

    def test_contract_doc_exists_with_required_clauses(self) -> None:
        contract = REPO_ROOT / "docs" / "app-flake-contract.md"
        assert contract.is_file(), "docs/app-flake-contract.md must exist (ADR D-54)"
        text = contract.read_text(encoding="utf-8")
        for clause in self.REQUIRED_CLAUSES:
            assert clause in text, f"docs/app-flake-contract.md missing clause {clause!r}"

    def test_contract_doc_referenced_in_agents_and_architecture(self) -> None:
        agents_text = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        assert "docs/app-flake-contract.md" in agents_text, (
            "AGENTS.md routing table must reference docs/app-flake-contract.md"
        )
        arch_text = (REPO_ROOT / "ARCHITECTURE.md").read_text(encoding="utf-8")
        assert "docs/app-flake-contract.md" in arch_text, (
            "ARCHITECTURE.md must reference docs/app-flake-contract.md"
        )
        decisions_text = (REPO_ROOT / "docs" / "DECISIONS.md").read_text(encoding="utf-8")
        assert re.search(r"\*\*D-54\*\*", decisions_text), "docs/DECISIONS.md must record ADR D-54"


class DigestBoardSpecStructuralTest(unittest.TestCase):
    """ADR D-54: docs/digest-board-flake-spec.md must exist and carry the
    required clauses (mirrors AppFlakeContractDocsTest)."""

    REQUIRED_CLAUSES = (
        "inputs.digest-board.inputs.nixpkgs.follows = \"nixpkgs\"",
        "GMAIL_MODE=draft-only",
        "WHATSAPP_READ_ONLY=1",
        "9130",
        "PrivateDevices",
        "watchdog-alert@%n.service",
        "/var/lib/comms/digest-board",
    )

    def test_spec_doc_exists_with_required_clauses(self) -> None:
        spec = REPO_ROOT / "docs" / "digest-board-flake-spec.md"
        assert spec.is_file(), (
            "docs/digest-board-flake-spec.md must exist (ADR D-54, Issue #34)"
        )
        text = spec.read_text(encoding="utf-8")
        for clause in self.REQUIRED_CLAUSES:
            assert clause in text, f"docs/digest-board-flake-spec.md missing clause {clause!r}"


class JobsearchServeSpecStructuralTest(unittest.TestCase):
    """ADR D-54: docs/jobsearch-serve-flake-spec.md must exist and carry required clauses."""

    REQUIRED_CLAUSES = (
        'inputs.jobsearch-serve.inputs.nixpkgs.follows = "nixpkgs"',
        "PrivateDevices = true",
        "watchdog-alert@%n.service",
        "/var/lib/jobsearch/jobsearch",
        "/var/lib/jobsearch/.cache/Tectonic",
        "RESUME_FACTS_PATH=/var/lib/hermes-shared/resume/facts.yaml",
        "RestartPreventExitStatus = 78",
        "8770",
        "jobsearch-serve.env",
    )

    def test_spec_doc_exists_with_required_clauses(self) -> None:
        spec = REPO_ROOT / "docs" / "jobsearch-serve-flake-spec.md"
        assert spec.is_file(), (
            "docs/jobsearch-serve-flake-spec.md must exist (ADR D-54, Issue #35)"
        )
        text = spec.read_text(encoding="utf-8")
        for clause in self.REQUIRED_CLAUSES:
            assert clause in text, f"docs/jobsearch-serve-flake-spec.md missing clause {clause!r}"


class WhatsappSpikeListenerSpecStructuralTest(unittest.TestCase):
    """ADR D-54: docs/whatsapp-spike-listener-flake-spec.md must exist and carry required clauses."""

    REQUIRED_CLAUSES = (
        'inputs.whatsapp-spike-listener.inputs.nixpkgs.follows = "nixpkgs"',
        "buildNpmPackage",
        "npmDepsHash",
        "WHATSAPP_READ_ONLY=1",
        "ARM_READ_ONLY_GUARD=1",
        "armReadOnlyGuard",
        "PrivateDevices = true",
        "watchdog-alert@%n.service",
        "/var/lib/comms/whatsapp-spike",
        "state/whatsapp_chats.json",
        "gitleaks",
    )

    def test_spec_doc_exists_with_required_clauses(self) -> None:
        spec = REPO_ROOT / "docs" / "whatsapp-spike-listener-flake-spec.md"
        assert spec.is_file(), (
            "docs/whatsapp-spike-listener-flake-spec.md must exist (ADR D-54, Issue #36)"
        )
        text = spec.read_text(encoding="utf-8")
        for clause in self.REQUIRED_CLAUSES:
            assert clause in text, (
                f"docs/whatsapp-spike-listener-flake-spec.md missing clause {clause!r}"
            )


class PrivateFlakePrefetchCustodyTest(unittest.TestCase):
    """ADR D-61 (extending D-44): PRIVATE_FLAKES_TOKEN must only be bound to the
    dedicated prefetch step in .github/workflows/ci.yml and never persisted to nix.conf."""

    STEP_NAME = "Prefetch private tfwe/* flake inputs into Nix store"

    def test_private_flakes_token_isolated_and_never_persisted(self) -> None:
        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        assert "nix.conf" not in ci_text, (
            "ci.yml must never write private flake tokens to nix.conf (ADR D-44/D-61)"
        )
        assert "JOBSEARCH_FLAKE_TOKEN" not in ci_text, (
            "Use the generic PRIVATE_FLAKES_TOKEN secret instead of repo-specific tokens (ADR D-61)"
        )
        steps = re.split(r"(?m)^      - name: ", ci_text)
        assert "PRIVATE_FLAKES_TOKEN" not in steps[0], (
            "PRIVATE_FLAKES_TOKEN must not be bound at job scope in ci (ADR D-44/D-61)"
        )
        token_steps = [s for s in steps[1:] if "PRIVATE_FLAKES_TOKEN" in s]
        assert len(token_steps) == 1, (
            f"Expected PRIVATE_FLAKES_TOKEN in exactly 1 step, found {len(token_steps)}"
        )
        step = token_steps[0]
        assert step.splitlines()[0].strip() == self.STEP_NAME
        assert "nix flake prefetch" in step
        assert "NIX_CONFIG=" in step

    def test_adrs_d61_to_d66_recorded_in_decisions(self) -> None:
        dec_text = (REPO_ROOT / "docs" / "DECISIONS.md").read_text(encoding="utf-8")
        assert "**D-61**" in dec_text, "docs/DECISIONS.md must record ADR D-61"
        assert "**D-62**" in dec_text, "docs/DECISIONS.md must record ADR D-62"
        assert "**D-63**" in dec_text, "docs/DECISIONS.md must record ADR D-63"
        assert "**D-64**" in dec_text, "docs/DECISIONS.md must record ADR D-64"
        assert "**D-65**" in dec_text, "docs/DECISIONS.md must record ADR D-65"
        assert "**D-66**" in dec_text, "docs/DECISIONS.md must record ADR D-66"

    def test_hermes_llm_arbiter_loop_guards(self) -> None:
        hermes_nix = (REPO_ROOT / "modules/hermes.nix").read_text(encoding="utf-8")
        for required in (
            "context_length: 65536",
            "max_tokens: 6144",
            "preserve_thinking: false",
        ):
            assert required in hermes_nix, f"modules/hermes.nix missing {required!r}"
        for forbidden in (
            "context_length: 131072",
            "max_tokens: 16384",
            "preserve_thinking: true",
        ):
            assert forbidden not in hermes_nix, f"modules/hermes.nix still contains {forbidden!r}"
        m = re.search(r"threshold_tokens:\s*(\d+)", hermes_nix)
        assert m is not None, "modules/hermes.nix missing compression.threshold_tokens"
        assert int(m.group(1)) <= 18000, f"compression.threshold_tokens={m.group(1)} exceeds 18000"
        m_thresh = re.search(r"compression:\s*\n(?:\s+\w+:[^\n]*\n)*?\s+threshold:\s*([0-9.]+)", hermes_nix)
        assert m_thresh is not None, "modules/hermes.nix missing compression.threshold"
        assert float(m_thresh.group(1)) <= 0.30, f"compression.threshold={m_thresh.group(1)} exceeds 0.30"
        m_bytes = re.search(r"tool_output:\s*\n\s*max_bytes:\s*(\d+)", hermes_nix)
        assert m_bytes is not None, "modules/hermes.nix missing tool_output.max_bytes"
        assert int(m_bytes.group(1)) <= 8000, f"tool_output.max_bytes={m_bytes.group(1)} exceeds 8000"
        m_chars = re.search(r"file_read_max_chars:\s*(\d+)", hermes_nix)
        assert m_chars is not None, "modules/hermes.nix missing file_read_max_chars"
        assert int(m_chars.group(1)) <= 16000, f"file_read_max_chars={m_chars.group(1)} exceeds 16000"


    def test_trip_resilience_ssd_usb_recover_and_watchdog(self) -> None:
        dec_text = (REPO_ROOT / "docs/DECISIONS.md").read_text(encoding="utf-8")
        assert "**D-87**" in dec_text, "docs/DECISIONS.md must record ADR D-87"

        cfg = (REPO_ROOT / "hosts/pi/configuration.nix").read_text(encoding="utf-8")
        assert 'systemd.settings.Manager.RuntimeWatchdogSec = "30s";' in cfg
        # Respect ADR D-81: never disable coredumps host-wide
        assert "systemd.coredump.settings.Coredump.Storage" not in cfg
        assert "systemd.coredump.extraConfig" not in cfg

        m = re.search(
            r"systemd\.services\.ssd-usb-recover\s*=\s*\{(.*?)\n  \};",
            cfg,
            re.DOTALL,
        )
        assert m is not None, "hosts/pi/configuration.nix missing ssd-usb-recover service"
        block = m.group(1)

        for required in (
            "restartIfChanged = false;",
            'unitConfig.OnFailure = [ "watchdog-alert@%n.service" ];',
            "mountpoint -q /mnt/ssd",
            "2109:3431",
            "e2fsck -p",
        ):
            assert required in block, f"ssd-usb-recover missing {required!r}"

        for forbidden in ("mkfs", "wipefs", "autoFormat", "e2fsck -y", "e2fsck -f"):
            assert forbidden not in block, f"ssd-usb-recover must not contain {forbidden!r}"

        mem = (REPO_ROOT / "modules/memory.nix").read_text(encoding="utf-8")
        assert mem.count('ConditionPathIsMountPoint = "/mnt/ssd";') >= 2


if __name__ == "__main__":
    unittest.main()
