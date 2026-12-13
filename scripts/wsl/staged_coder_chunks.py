#!/usr/bin/env python3
"""Parse Stage-1 work-unit manifests and build fresh-context Stage-2 prompts."""

from __future__ import annotations

import argparse
import json
import posixpath
import re
import sys
from pathlib import Path

CUSTODY_PREFIXES = ("secrets/", ".git/", ".github/", ".githooks/", "scripts/wsl/")
CUSTODY_FILES = {
    ".sops.yaml",
    "scripts/review-diff.sh",
    "scripts/review_diff.py",
    "scripts/check.sh",
}
CUSTODY_DIRS = {p.rstrip("/") for p in CUSTODY_PREFIXES}
UNIT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
FENCED_WORK_UNITS_RE = re.compile(
    r"```work-units-json\s*\n(.*?)```",
    re.DOTALL | re.IGNORECASE,
)
FENCED_JSON_RE = re.compile(
    r"```json\s*\n(.*?)```",
    re.DOTALL | re.IGNORECASE,
)
SHARED_CONTRACT_RE = re.compile(
    r"^##\s+Shared Contract\s*\n(.*?)(?=^##\s+|\Z)",
    re.MULTILINE | re.DOTALL | re.IGNORECASE,
)


class ChunkSpecError(ValueError):
    """Raised when a work-units manifest is malformed or violates custody."""


def _normalize_repo_path(raw: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ChunkSpecError("file path must be a non-empty string")
    cleaned = raw.strip().replace("\\", "/")
    if cleaned.startswith("/") or re.match(r"^[A-Za-z]:/", cleaned):
        raise ChunkSpecError(f"absolute path not allowed in work unit: {raw}")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    norm = posixpath.normpath(cleaned)
    if norm in ("", ".") or norm == ".." or norm.startswith("../"):
        raise ChunkSpecError(f"path traversal not allowed in work unit: {raw}")
    return norm


def _assert_not_custody(norm_path: str) -> None:
    if (
        norm_path in CUSTODY_FILES
        or norm_path in CUSTODY_DIRS
        or any(norm_path.startswith(prefix) for prefix in CUSTODY_PREFIXES)
    ):
        raise ChunkSpecError(f"work unit targets protected custody path: {norm_path}")


def extract_shared_contract(plan_text: str) -> str:
    match = SHARED_CONTRACT_RE.search(plan_text)
    if match:
        return match.group(1).strip()
    return ""


def _find_manifest_json(plan_text: str) -> dict | None:
    match = FENCED_WORK_UNITS_RE.search(plan_text)
    if match:
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError as exc:
            raise ChunkSpecError(f"invalid work-units-json block: {exc}") from exc
        if not isinstance(payload, dict):
            raise ChunkSpecError("work-units-json block must be a JSON object")
        return payload

    for json_match in FENCED_JSON_RE.finditer(plan_text):
        raw_block = json_match.group(1)
        if '"work_units"' not in raw_block:
            continue
        try:
            payload = json.loads(raw_block)
        except json.JSONDecodeError as exc:
            raise ChunkSpecError(f"invalid work_units JSON block: {exc}") from exc
        if isinstance(payload, dict) and "work_units" in payload:
            return payload
    return None


def parse_plan(
    plan_text: str,
    *,
    mode: str = "auto",
    min_units: int = 3,
    max_units: int = 8,
) -> dict:
    """Resolve Stage-2 execution mode and validate any work-unit manifest."""
    if mode not in ("auto", "monolithic", "chunked"):
        raise ChunkSpecError(f"unsupported stage2 mode: {mode}")
    if min_units < 1:
        raise ChunkSpecError(f"min_units must be >= 1 (got {min_units})")
    if max_units < 1:
        raise ChunkSpecError(f"max_units must be >= 1 (got {max_units})")

    if mode == "monolithic":
        return {"mode": "monolithic", "shared_contract": "", "work_units": []}

    payload = _find_manifest_json(plan_text)
    if payload is None:
        if mode == "chunked":
            raise ChunkSpecError(
                "chunked mode requested, but plan has no ```work-units-json block"
            )
        return {"mode": "monolithic", "shared_contract": "", "work_units": []}

    raw_units = payload.get("work_units")
    if not isinstance(raw_units, list) or not raw_units:
        raise ChunkSpecError("work_units must be a non-empty JSON list")
    if len(raw_units) > max_units:
        raise ChunkSpecError(
            f"work_units count ({len(raw_units)}) exceeds max_units ({max_units})"
        )

    validated_units: list[dict] = []
    seen_ids: set[str] = set()
    for idx, entry in enumerate(raw_units, 1):
        if not isinstance(entry, dict):
            raise ChunkSpecError(f"work_units[{idx}] must be an object")
        unit_id = str(entry.get("id", "")).strip()
        if not UNIT_ID_RE.match(unit_id):
            raise ChunkSpecError(f"invalid work unit id: {unit_id!r}")
        if unit_id in seen_ids:
            raise ChunkSpecError(f"duplicate work unit id: {unit_id}")
        seen_ids.add(unit_id)

        raw_files = entry.get("files")
        if not isinstance(raw_files, list) or not raw_files:
            raise ChunkSpecError(f"work unit {unit_id} must list at least one file")
        files: list[str] = []
        for raw_f in raw_files:
            norm_f = _normalize_repo_path(raw_f)
            _assert_not_custody(norm_f)
            if norm_f not in files:
                files.append(norm_f)

        raw_reads = entry.get("read_files", [])
        if not isinstance(raw_reads, list):
            raise ChunkSpecError(f"work unit {unit_id} read_files must be a list")
        read_files: list[str] = []
        for raw_r in raw_reads:
            norm_r = _normalize_repo_path(raw_r)
            if norm_r not in read_files:
                read_files.append(norm_r)

        instructions = str(entry.get("instructions", "")).strip()
        if not instructions:
            raise ChunkSpecError(f"work unit {unit_id} has empty instructions")

        validated_units.append(
            {
                "id": unit_id,
                "files": files,
                "read_files": read_files,
                "instructions": instructions,
            }
        )

    if mode == "auto" and len(validated_units) < min_units:
        return {"mode": "monolithic", "shared_contract": "", "work_units": []}

    return {
        "mode": "chunked",
        "shared_contract": extract_shared_contract(plan_text),
        "work_units": validated_units,
    }


def render_worker_prompt(
    *,
    shared_contract: str,
    unit: dict,
    idx: int,
    total: int,
    repo_dir: str,
    branch: str,
    diff_stat: str = "",
    prior_error_tail: str = "",
) -> str:
    """Build a compact, single-unit prompt for a 0-token local qwen4 worker."""
    target_list = "\n".join(f"- {p}" for p in unit["files"])
    read_list = (
        "\n".join(f"- {p}" for p in unit.get("read_files", []))
        if unit.get("read_files")
        else "- (none)"
    )

    sections = [
        f"You are Stage-2 worker {idx}/{total} ({unit['id']}) in {repo_dir} on branch {branch}.",
        "",
        "CRITICAL EFFICIENCY & SAFETY RULES:",
        "- Context window is strictly 65k tokens. Do NOT explore unrelated files or run repo-wide searches.",
        "- Edit ONLY the target file(s) listed below. Read only target files and listed read-only reference files.",
        "- Do NOT run `./scripts/check.sh`, `nix flake lock`, `git commit`, `git push`, or `nixos-rebuild`.",
        "- Never touch secrets/, .sops.yaml, .github/, .githooks/, scripts/wsl/, scripts/review-diff.sh, scripts/review_diff.py, or scripts/check.sh.",
        "- When finished editing your target file(s), STOP immediately.",
        "",
        "=== TARGET FILES (EDIT ONLY THESE) ===",
        target_list,
        "",
        "=== READ-ONLY REFERENCE FILES ===",
        read_list,
        "",
        "=== WORK UNIT INSTRUCTIONS ===",
        unit["instructions"],
    ]

    if shared_contract.strip():
        sections.extend(["", "=== SHARED INTERFACE CONTRACT ===", shared_contract.strip()])

    if diff_stat.strip():
        sections.extend(
            [
                "",
                "=== FILES ALREADY MODIFIED BY PRIOR WORKERS (GIT DIFF STAT) ===",
                diff_stat.strip(),
            ]
        )

    if prior_error_tail.strip():
        sections.extend(
            [
                "",
                "=== PRIOR ATTEMPT FAILURE TAIL (RETRY THIS UNIT ONLY) ===",
                prior_error_tail.strip(),
            ]
        )

    return "\n".join(sections) + "\n"


def _cmd_parse(args: argparse.Namespace) -> int:
    plan_text = Path(args.plan_file).read_text(encoding="utf-8", errors="replace")
    result = parse_plan(
        plan_text,
        mode=args.mode,
        min_units=args.min_units,
        max_units=args.max_units,
    )
    out_json = json.dumps(result, indent=2) + "\n"
    if args.out:
        Path(args.out).write_text(out_json, encoding="utf-8")
    else:
        sys.stdout.write(out_json)
    return 0


def _cmd_render(args: argparse.Namespace) -> int:
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    units = manifest.get("work_units", [])
    idx = args.index
    if idx < 1 or idx > len(units):
        raise ChunkSpecError(f"worker index {idx} out of range 1..{len(units)}")
    diff_stat = (
        Path(args.diff_stat_file).read_text(encoding="utf-8", errors="replace")
        if args.diff_stat_file and Path(args.diff_stat_file).is_file()
        else ""
    )
    prior_tail = (
        Path(args.prior_error_file).read_text(encoding="utf-8", errors="replace")
        if args.prior_error_file and Path(args.prior_error_file).is_file()
        else ""
    )
    prompt = render_worker_prompt(
        shared_contract=manifest.get("shared_contract", ""),
        unit=units[idx - 1],
        idx=idx,
        total=len(units),
        repo_dir=args.repo_dir,
        branch=args.branch,
        diff_stat=diff_stat,
        prior_error_tail=prior_tail,
    )
    Path(args.out).write_text(prompt, encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stage-2 chunked worker helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_parse = sub.add_parser("parse", help="Parse and validate Stage-1 plan manifest")
    p_parse.add_argument("--plan-file", required=True)
    p_parse.add_argument("--mode", default="auto")
    p_parse.add_argument("--min-units", type=int, default=3)
    p_parse.add_argument("--max-units", type=int, default=8)
    p_parse.add_argument("--out", default="")
    p_parse.set_defaults(func=_cmd_parse)

    p_render = sub.add_parser("render", help="Render prompt for one Stage-2 worker")
    p_render.add_argument("--manifest", required=True)
    p_render.add_argument("--index", type=int, required=True)
    p_render.add_argument("--repo-dir", required=True)
    p_render.add_argument("--branch", required=True)
    p_render.add_argument("--diff-stat-file", default="")
    p_render.add_argument("--prior-error-file", default="")
    p_render.add_argument("--out", required=True)
    p_render.set_defaults(func=_cmd_render)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ChunkSpecError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
