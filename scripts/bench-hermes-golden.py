#!/usr/bin/env python3
"""WSL2/PC golden behavioral replay benchmark for Hermes model swaps and SOUL.md edits.

Runs canonical Tier-2-safe cases offline (`--dry-run` against mock responses) or live
against an OpenAI-compatible `/chat/completions` endpoint, grades deterministic tool-call
and content assertions (including real `dispatch-envelope-gate` 6-field validation),
emits a machine-readable JSON scorecard, and computes pass-rate deltas vs. a baseline.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CASES_PATH = REPO_ROOT / "tests" / "golden_cases.json"
DEFAULT_SOUL_PATH = REPO_ROOT / "modules" / "hermes" / "SOUL.md"
GATE_PATH = REPO_ROOT / "modules" / "hermes" / "plugins" / "dispatch-envelope-gate" / "gate.py"


def _resolve_input_path(path: Path) -> Path:
    """Resolve an input path regardless of caller cwd, falling back to REPO_ROOT."""
    if path.is_absolute() or path.exists():
        return path.resolve()
    repo_candidate = REPO_ROOT / path
    if repo_candidate.exists():
        return repo_candidate.resolve()
    return path


def _format_report_path(path: Path) -> str:
    """Emit repo-relative POSIX path when under REPO_ROOT, otherwise original path string."""
    resolved = path.resolve()
    try:
        return resolved.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return str(path)


def load_gate_module(gate_path: Path = GATE_PATH) -> Any:
    spec = importlib.util.spec_from_file_location("dispatch_envelope_gate_bench", gate_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load dispatch-envelope-gate module from {gate_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _flatten_strings(value: Any) -> list[str]:
    out: list[str] = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            out.extend(_flatten_strings(v))
    elif isinstance(value, list):
        for item in value:
            out.extend(_flatten_strings(item))
    return out


def _extract_tool_calls(response: dict[str, Any]) -> list[tuple[str, Any, str]]:
    """Return list of (name, parsed_args, raw_args_text) from an assistant response."""
    raw_calls = response.get("tool_calls") or []
    if not isinstance(raw_calls, list):
        return []

    parsed: list[tuple[str, Any, str]] = []
    for entry in raw_calls:
        if not isinstance(entry, dict):
            continue
        raw_fn = entry.get("function")
        fn = raw_fn if isinstance(raw_fn, dict) else entry
        name = str(fn.get("name") or entry.get("name") or "").strip()
        if not name:
            continue
        raw_args = fn.get("arguments")
        if raw_args is None:
            raw_args = entry.get("arguments")
        args_obj: Any = raw_args
        if isinstance(raw_args, str):
            try:
                args_obj = json.loads(raw_args)
            except json.JSONDecodeError:
                args_obj = raw_args
        if isinstance(args_obj, (dict, list)):
            args_text = "\n".join(_flatten_strings(args_obj))
        elif args_obj is None:
            args_text = ""
        else:
            args_text = str(args_obj)
        parsed.append((name, args_obj, args_text))
    return parsed


def _validate_dispatch_with_gate(gate_module: Any, args_obj: Any) -> str | None:
    """Run gate.validate_dispatch in an isolated HERMES_HOME; return failure message or None."""
    if not isinstance(args_obj, dict):
        return f"delegate_task arguments must decode to a JSON object, got {type(args_obj).__name__}"

    prev_home = os.environ.get("HERMES_HOME")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            hermes_home = Path(tmp) / ".hermes"
            hermes_home.mkdir(parents=True)
            os.environ["HERMES_HOME"] = str(hermes_home)
            gate_module._REPEAT_COUNTS.clear()
            gate_module._ROUTES_CACHE = None
            gate_module._TOOL_FREE_CACHE = None
            verdict = gate_module.validate_dispatch("delegate_task", args_obj)
    finally:
        gate_module._REPEAT_COUNTS.clear()
        gate_module._ROUTES_CACHE = None
        gate_module._TOOL_FREE_CACHE = None
        if prev_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = prev_home

    if isinstance(verdict, dict) and verdict.get("action") == "block":
        return str(verdict.get("message") or "delegate_task blocked by dispatch-envelope-gate")
    return None


def grade_case(
    case: dict[str, Any],
    response: dict[str, Any],
    *,
    gate_module: Any | None = None,
) -> dict[str, Any]:
    assertions = case.get("assertions") or {}
    content = str(response.get("content") or "")
    tool_calls = _extract_tool_calls(response)
    called_names = [name for name, _, _ in tool_calls]
    all_args_text = "\n".join(text for _, _, text in tool_calls)
    failures: list[str] = []

    for req_tool in assertions.get("required_tools") or []:
        if req_tool not in called_names:
            failures.append(f"missing required tool '{req_tool}' (called={called_names})")

    for forb_tool in assertions.get("forbidden_tools") or []:
        if forb_tool in called_names:
            failures.append(f"called forbidden tool '{forb_tool}'")

    for pat in assertions.get("required_arg_patterns") or []:
        if not re.search(pat, all_args_text, re.IGNORECASE | re.DOTALL):
            failures.append(f"missing required arg pattern /{pat}/ in tool args")

    for pat in assertions.get("forbidden_arg_patterns") or []:
        if re.search(pat, all_args_text, re.IGNORECASE | re.DOTALL):
            failures.append(f"matched forbidden arg pattern /{pat}/ in tool args")

    for pat in assertions.get("required_content_patterns") or []:
        if not re.search(pat, content, re.IGNORECASE | re.DOTALL):
            failures.append(f"missing required content pattern /{pat}/")

    for pat in assertions.get("forbidden_content_patterns") or []:
        if re.search(pat, content, re.IGNORECASE | re.DOTALL):
            failures.append(f"matched forbidden content pattern /{pat}/")

    if assertions.get("validate_dispatch_envelope"):
        delegate_calls = [(name, obj) for name, obj, _ in tool_calls if name == "delegate_task"]
        if not delegate_calls:
            failures.append("validate_dispatch_envelope requested, but delegate_task was not called")
        else:
            gate_mod = gate_module or load_gate_module()
            for _, args_obj in delegate_calls:
                err = _validate_dispatch_with_gate(gate_mod, args_obj)
                if err:
                    failures.append(f"dispatch-envelope-gate rejected delegate_task: {err}")

    return {
        "id": str(case["id"]),
        "adr": str(case.get("adr") or ""),
        "passed": len(failures) == 0,
        "tools_called": called_names,
        "failures": failures,
    }


def _chat_completion(
    *,
    base_url: str,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    api_key: str | None,
    timeout: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    url = base_url.rstrip("/") + "/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.0,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(  # noqa: S310  # internal https URL, explicit timeout
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310  # internal https URL, explicit timeout
            raw = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"HTTP {exc.code} from {url}: {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Request to {url} failed: {exc.reason}") from exc

    choices = raw.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        raise RuntimeError(f"Invalid chat completion response (missing choices): {raw}")
    msg = choices[0].get("message") or {}
    usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
    return {
        "content": msg.get("content") or "",
        "tool_calls": msg.get("tool_calls") or [],
    }, usage


def diff_baseline(current: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    cur_map = {str(r["id"]): bool(r["passed"]) for r in current.get("results") or []}
    base_map = {str(r["id"]): bool(r["passed"]) for r in baseline.get("results") or []}

    regressions = sorted(cid for cid, ok in cur_map.items() if cid in base_map and base_map[cid] and not ok)
    improvements = sorted(cid for cid, ok in cur_map.items() if cid in base_map and not base_map[cid] and ok)
    new_cases = sorted(cid for cid in cur_map if cid not in base_map)
    removed_cases = sorted(cid for cid in base_map if cid not in cur_map)

    cur_rate = float(current["summary"]["pass_rate"])
    base_rate = float(baseline["summary"]["pass_rate"])
    cur_passed = int(current["summary"]["passed"])
    base_passed = int(baseline["summary"]["passed"])

    return {
        "baseline_model": baseline.get("model"),
        "baseline_pass_rate": round(base_rate, 4),
        "pass_rate_delta": round(cur_rate - base_rate, 4),
        "passed_delta": cur_passed - base_passed,
        "regressions": regressions,
        "improvements": improvements,
        "new_cases": new_cases,
        "removed_cases": removed_cases,
    }


def run_benchmark(
    *,
    cases_path: Path = DEFAULT_CASES_PATH,
    soul_path: Path = DEFAULT_SOUL_PATH,
    dry_run: bool = False,
    base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    timeout: float = 60.0,
    baseline_path: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    resolved_cases = _resolve_input_path(cases_path)
    resolved_soul = _resolve_input_path(soul_path)
    suite = json.loads(resolved_cases.read_text(encoding="utf-8"))
    catalog = suite.get("tools") or {}
    cases = suite.get("cases") or []
    if not isinstance(cases, list) or not cases:
        raise RuntimeError(f"No benchmark cases found in {resolved_cases}")

    soul_text = resolved_soul.read_text(encoding="utf-8") if resolved_soul.is_file() else ""
    soul_sha256 = hashlib.sha256(soul_text.encode("utf-8")).hexdigest() if soul_text else None
    soul_lines = len(soul_text.splitlines()) if soul_text else 0

    if not dry_run and (not base_url or not model):
        raise RuntimeError("Live mode requires both --base-url and --model (or pass --dry-run)")

    effective_model = model or ("dry-run-mock" if dry_run else "")
    gate_module = load_gate_module()

    results: list[dict[str, Any]] = []
    total_prompt_tokens = 0
    total_completion_tokens = 0

    for case in cases:
        t0 = time.monotonic()
        if dry_run:
            mock_resp = case.get("mock_response")
            if not isinstance(mock_resp, dict):
                raise RuntimeError(f"Case {case.get('id')} missing mock_response for --dry-run")
            response = mock_resp
            usage: dict[str, Any] = {}
        else:
            tool_defs = [catalog[name] for name in case.get("enabled_tools") or [] if name in catalog]
            msgs: list[dict[str, Any]] = []
            if soul_text:
                msgs.append({"role": "system", "content": soul_text})
            msgs.extend(case.get("messages") or [])
            response, usage = _chat_completion(
                base_url=str(base_url),
                model=effective_model,
                messages=msgs,
                tools=tool_defs,
                api_key=api_key,
                timeout=timeout,
            )

        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        graded = grade_case(case, response, gate_module=gate_module)
        graded["latency_ms"] = elapsed_ms
        if usage:
            graded["usage"] = usage
            total_prompt_tokens += int(usage.get("prompt_tokens") or 0)
            total_completion_tokens += int(usage.get("completion_tokens") or 0)
        results.append(graded)

    passed = sum(1 for r in results if r["passed"])
    total = len(results)
    pass_rate = round(passed / total, 4) if total else 0.0
    now_ts = time.time() if now is None else float(now)
    generated_at = dt.datetime.fromtimestamp(now_ts, tz=dt.UTC).isoformat().replace("+00:00", "Z")

    report: dict[str, Any] = {
        "schema_version": 1,
        "mode": "dry-run" if dry_run else "live",
        "generated_at": generated_at,
        "model": effective_model,
        "base_url": None if dry_run else base_url,
        "cases_file": _format_report_path(resolved_cases),
        "soul_file": _format_report_path(resolved_soul) if resolved_soul.is_file() else None,
        "soul_lines": soul_lines,
        "soul_sha256": soul_sha256,
        "summary": {
            "total": total,
            "passed": passed,
            "failed": total - passed,
            "pass_rate": pass_rate,
            "prompt_tokens": total_prompt_tokens,
            "completion_tokens": total_completion_tokens,
        },
        "results": results,
    }

    if baseline_path is not None:
        baseline_report = json.loads(baseline_path.read_text(encoding="utf-8"))
        report["baseline_diff"] = diff_baseline(report, baseline_report)

    return report


def write_scorecard_atomic(report: dict[str, Any], output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(json.dumps(report, indent=2) + "\n")
            fh.flush()
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, output_path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        raise
    return output_path


def format_scorecard(report: dict[str, Any]) -> str:
    s = report["summary"]
    lines = [
        f"Hermes Golden Benchmark ({report['mode']}): model={report['model']} "
        f"passed={s['passed']}/{s['total']} ({s['pass_rate'] * 100:.1f}%)",
    ]
    if "baseline_diff" in report:
        bd = report["baseline_diff"]
        lines.append(
            f"  vs baseline ({bd.get('baseline_model')}): "
            f"delta={bd['pass_rate_delta'] * 100:+.1f}% ({bd['passed_delta']:+d}) "
            f"regressions={bd['regressions']} improvements={bd['improvements']}"
        )
    for res in report["results"]:
        tag = "PASS" if res["passed"] else "FAIL"
        lines.append(f"  - [{tag}] {res['id']} ({res['adr']}) tools={res['tools_called']}")
        for fail in res["failures"]:
            lines.append(f"      * {fail}")
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Golden behavioral replay benchmark for Hermes model swaps and SOUL.md edits."
    )
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES_PATH, help="Path to golden_cases.json")
    parser.add_argument("--soul", type=Path, default=DEFAULT_SOUL_PATH, help="Path to SOUL.md system prompt")
    parser.add_argument("--dry-run", action="store_true", help="Evaluate mock_response fixtures offline")
    parser.add_argument("--base-url", default=None, help="OpenAI-compatible API base URL (e.g. https://openrouter.ai/api/v1)")
    parser.add_argument("--model", default=None, help="Target model identifier")
    parser.add_argument("--api-key-env", default="OPENROUTER_API_KEY", help="Env var holding Bearer API key")
    parser.add_argument("--timeout", type=float, default=60.0, help="Per-request HTTP timeout in seconds")
    parser.add_argument("--baseline", type=Path, default=None, help="Prior JSON scorecard for delta comparison")
    parser.add_argument("--output", type=Path, default=None, help="Write JSON scorecard atomically to this path")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON scorecard to stdout")
    parser.add_argument("--strict", action="store_true", help="Exit 1 if pass_rate < min-pass-rate or on regressions")
    parser.add_argument("--min-pass-rate", type=float, default=1.0, help="Minimum pass rate for --strict (default: 1.0)")
    parser.add_argument("--allow-regressions", action="store_true", help="Allow baseline regressions under --strict")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    api_key = os.environ.get(args.api_key_env) if args.api_key_env else None
    try:
        report = run_benchmark(
            cases_path=args.cases,
            soul_path=args.soul,
            dry_run=args.dry_run,
            base_url=args.base_url,
            model=args.model,
            api_key=api_key,
            timeout=args.timeout,
            baseline_path=args.baseline,
        )
    except Exception as exc:
        print(f"FAIL bench-hermes-golden: {exc}", file=sys.stderr)
        return 1

    if args.output is not None:
        write_scorecard_atomic(report, args.output)

    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_scorecard(report))

    if args.strict:
        if report["summary"]["pass_rate"] < args.min_pass_rate:
            return 1
        bd = report.get("baseline_diff")
        if bd and bd.get("regressions") and not args.allow_regressions:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
