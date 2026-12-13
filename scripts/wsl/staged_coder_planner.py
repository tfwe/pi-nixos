#!/usr/bin/env python3
"""Stage-1 agy quota tracking and fallback planner (OpenRouter / local llm-arbiter)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

QUOTA_PATTERNS = re.compile(
    r"(quota|rate[ _-]?limit|resource_exhausted|too many requests|http\s*429|\b429\b|insufficient[ _-]?credits?|usage limit)",
    re.IGNORECASE,
)


class PlannerError(RuntimeError):
    """Raised when a fallback Stage-1 planner call fails."""


def count_today_agy_calls(
    journal_path: Path,
    *,
    today_utc: str | None = None,
) -> int:
    """Count agy calls logged for today's UTC date in agy-usage.jsonl."""
    if not journal_path.is_file():
        return 0
    day = today_utc or dt.datetime.now(dt.UTC).strftime("%Y-%m-%d")
    count = 0
    for raw_line in journal_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        ts_val = (
            entry.get("ts")
            or entry.get("timestamp")
            or entry.get("started_at")
            or entry.get("time")
            or ""
        )
        if isinstance(ts_val, str) and ts_val.startswith(day):
            count += 1
    return count


def check_agy_output(
    rc: int,
    output_text: str,
    *,
    stderr_text: str = "",
) -> tuple[bool, str]:
    """Return (is_valid, failure_reason) for a Stage-1 agy-run output."""
    text = output_text.strip()
    err = stderr_text.strip()
    lines = text.splitlines() if text else []
    if err and QUOTA_PATTERNS.search(err):
        return False, "agy_quota_or_rate_limit"
    if (rc != 0 or len(lines) < 10) and QUOTA_PATTERNS.search(text):
        return False, "agy_quota_or_rate_limit"
    if rc != 0:
        return False, f"agy_exit_{rc}"
    if not text or "no output produced" in text.lower():
        return False, "agy_empty_output"
    if len(lines) < 10:
        return False, "agy_plan_too_short"
    return True, "ok"


def call_openai_compat_planner(
    *,
    base_url: str,
    api_key: str,
    model: str,
    prompt_text: str,
    provider: str,
    max_tokens: int = 8192,
    timeout: int = 180,
) -> str:
    """Call an OpenAI-compatible chat completions endpoint to generate a Stage-1 plan."""
    url = base_url.rstrip("/") + "/chat/completions"
    if not url.startswith(("http://", "https://")):
        raise PlannerError(f"unsupported planner URL scheme: {url}")

    body: dict = {
        "model": model,
        "messages": [{"role": "user", "content": prompt_text}],
        "temperature": 0.2,
        "max_tokens": max_tokens,
    }
    if provider == "deepseek":
        body["reasoning"] = {"effort": "low"}
    elif provider == "local":
        body["chat_template_kwargs"] = {
            "reasoning_effort": "low",
            "preserve_thinking": False,
        }

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    req = urllib.request.Request(  # noqa: S310
        url,
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise PlannerError(f"HTTP {exc.code} from {provider} planner: {detail}") from exc
    except Exception as exc:
        raise PlannerError(f"request failed for {provider} planner: {exc}") from exc

    try:
        payload = json.loads(raw)
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
        raise PlannerError(f"malformed response from {provider} planner") from exc

    if not isinstance(content, str) or len(content.strip()) < 100:
        raise PlannerError(f"{provider} planner returned empty or too-short blueprint")
    return content.strip() + "\n"


def _cmd_check_budget(args: argparse.Namespace) -> int:
    used = count_today_agy_calls(Path(args.journal), today_utc=args.today_utc or None)
    if args.limit > 0 and used >= args.limit:
        print(f"EXCEEDED {used}/{args.limit}")
        return 3
    print(f"ALLOW {used}/{args.limit}")
    return 0


def _cmd_check_output(args: argparse.Namespace) -> int:
    text = (
        Path(args.file).read_text(encoding="utf-8", errors="replace")
        if Path(args.file).is_file()
        else ""
    )
    err = (
        Path(args.stderr_file).read_text(encoding="utf-8", errors="replace")
        if args.stderr_file and Path(args.stderr_file).is_file()
        else ""
    )
    ok, reason = check_agy_output(args.rc, text, stderr_text=err)
    print(reason)
    return 0 if ok else 4


def _cmd_plan(args: argparse.Namespace) -> int:
    api_key = os.environ.get(args.api_key_env, "")
    if not api_key:
        raise PlannerError(f"missing API key in env var {args.api_key_env}")
    prompt_text = Path(args.prompt_file).read_text(encoding="utf-8", errors="replace")
    plan_text = call_openai_compat_planner(
        base_url=args.base_url,
        api_key=api_key,
        model=args.model,
        prompt_text=prompt_text,
        provider=args.provider,
        max_tokens=args.max_tokens,
        timeout=args.timeout,
    )
    Path(args.out).write_text(plan_text, encoding="utf-8")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stage-1 planner quota & fallback helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_budget = sub.add_parser("check-budget", help="Check daily agy call count against limit")
    p_budget.add_argument("--journal", required=True)
    p_budget.add_argument("--limit", type=int, default=0)
    p_budget.add_argument("--today-utc", default="")
    p_budget.set_defaults(func=_cmd_check_budget)

    p_out = sub.add_parser("check-output", help="Check agy-run exit code and output for quota/errors")
    p_out.add_argument("--rc", type=int, required=True)
    p_out.add_argument("--file", required=True)
    p_out.add_argument("--stderr-file", default="")
    p_out.set_defaults(func=_cmd_check_output)

    p_plan = sub.add_parser("plan", help="Generate Stage-1 blueprint via fallback OpenAI-compat API")
    p_plan.add_argument("--provider", choices=("local", "deepseek"), required=True)
    p_plan.add_argument("--base-url", required=True)
    p_plan.add_argument("--api-key-env", required=True)
    p_plan.add_argument("--model", required=True)
    p_plan.add_argument("--prompt-file", required=True)
    p_plan.add_argument("--out", required=True)
    p_plan.add_argument("--max-tokens", type=int, default=8192)
    p_plan.add_argument("--timeout", type=int, default=180)
    p_plan.set_defaults(func=_cmd_plan)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except PlannerError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
