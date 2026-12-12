#!/usr/bin/env python3
"""WSL2/PC-only headless-browser smoke and screenshot verification for Pi web UIs.

Targets hermes-dashboard, digest-board, jobsearch-serve, govee-lights, and photoprism over
Tailscale using runtime environment variables (never hardcoded IPs, *.ts.net
hostnames, or credentials).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


@dataclass(frozen=True)
class AppSpec:
    """Declarative verification spec for a Pi web UI."""

    name: str
    url_env: str
    default_port: int
    port_env: str | None
    landmark_selectors: tuple[str, ...]
    auth_user_envs: tuple[str, ...] = ()
    auth_pass_envs: tuple[str, ...] = ()


APP_SPECS: tuple[AppSpec, ...] = (
    AppSpec(
        name="hermes-dashboard",
        url_env="PI_UI_HERMES_DASHBOARD_URL",
        default_port=9119,
        port_env="PI_UI_HERMES_DASHBOARD_PORT",
        landmark_selectors=("main", '[role="main"]', "#app", "#root", "nav", "header", "h1"),
        auth_user_envs=("PI_UI_HERMES_USER", "HERMES_DASHBOARD_USER", "PI_UI_BASIC_AUTH_USER"),
        auth_pass_envs=("PI_UI_HERMES_PASS", "HERMES_DASHBOARD_PASS", "PI_UI_BASIC_AUTH_PASS"),
    ),
    AppSpec(
        name="digest-board",
        url_env="PI_UI_DIGEST_BOARD_URL",
        default_port=9130,
        port_env="PI_UI_DIGEST_BOARD_PORT",
        landmark_selectors=("main", '[role="main"]', "header", "h1", ".board", "#app"),
    ),
    AppSpec(
        name="govee-lights",
        url_env="PI_UI_GOVEE_LIGHTS_URL",
        default_port=8900,
        port_env="PI_UI_GOVEE_LIGHTS_PORT",
        landmark_selectors=("main", '[role="main"]', "header", "h1", "#app", "button"),
    ),
    AppSpec(
        name="jobsearch-serve",
        url_env="PI_UI_JOBSEARCH_URL",
        default_port=8770,
        port_env="PI_UI_JOBSEARCH_PORT",
        landmark_selectors=("main", '[role="main"]', "header", "h1", "table", "#app"),
    ),
    AppSpec(
        name="photoprism",
        url_env="PI_UI_PHOTOPRISM_URL",
        default_port=2342,
        port_env="PI_UI_PHOTOPRISM_PORT",
        landmark_selectors=("#photoprism", "#app", ".v-application", "main", "form", "input"),
    ),
)

APP_SPEC_MAP: dict[str, AppSpec] = {spec.name: spec for spec in APP_SPECS}

VISION_DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
VISION_DEFAULT_MODEL = "google/gemma-4-31b-it:free"
VISION_API_KEY_ENV = "OPENROUTER_API_KEY"
VISION_TIMEOUT_S = 60


@dataclass(frozen=True)
class ResolvedTarget:
    """Resolved runtime target URL and optional HTTP basic-auth credentials."""

    name: str
    url: str
    landmark_selectors: tuple[str, ...]
    username: str | None = None
    password: str | None = None


@dataclass
class AppCheckResult:
    """Outcome of verifying a single Pi web UI."""

    name: str
    url: str
    ok: bool
    status_code: int | None = None
    title: str = ""
    matched_landmark: str | None = None
    console_errors: list[str] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)
    screenshot_path: str | None = None
    error: str | None = None


@dataclass
class VisionVerdict:
    """Result of vision grading for a single app screenshot."""

    name: str
    verdict: str
    summary: str
    findings: list[dict] = field(default_factory=list)
    error: str | None = None


def _first_nonempty(env: Mapping[str, str], keys: Sequence[str]) -> str | None:
    for key in keys:
        val = env.get(key, "").strip()
        if val:
            return val
    return None


def _normalize_base_url(raw_host: str, port: int) -> str:
    candidate = raw_host.strip().rstrip("/")
    if "://" not in candidate:
        candidate = f"http://{candidate}"
    parsed = urlparse(candidate)
    if not parsed.hostname:
        raise ValueError(f"Invalid PI_UI_HOST value: {raw_host!r}")
    scheme = parsed.scheme or "http"
    return f"{scheme}://{parsed.hostname}:{port}/"


def resolve_targets(
    app_names: Sequence[str],
    env: Mapping[str, str] | None = None,
) -> list[ResolvedTarget]:
    """Resolve URLs and optional basic-auth credentials from runtime env vars."""
    env_map = os.environ if env is None else env
    base_host = env_map.get("PI_UI_HOST", "").strip()
    targets: list[ResolvedTarget] = []

    for name in app_names:
        spec = APP_SPEC_MAP.get(name)
        if spec is None:
            valid = ", ".join(APP_SPEC_MAP)
            raise ValueError(f"Unknown app {name!r}; expected one of: {valid}")

        override_url = env_map.get(spec.url_env, "").strip()
        if override_url:
            parsed = urlparse(override_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError(f"Invalid URL in {spec.url_env}: {override_url!r}")
            url = override_url
        else:
            if not base_host:
                raise ValueError(
                    f"Missing target for {name}: set {spec.url_env} or PI_UI_HOST at runtime."
                )
            port = spec.default_port
            if spec.port_env and env_map.get(spec.port_env, "").strip():
                try:
                    port = int(env_map[spec.port_env].strip())
                except ValueError as exc:
                    raise ValueError(f"Invalid port in {spec.port_env}") from exc
                if not (1 <= port <= 65535):
                    raise ValueError(f"Port out of range in {spec.port_env}: {port}")
            url = _normalize_base_url(base_host, port)

        username = _first_nonempty(env_map, spec.auth_user_envs)
        password = _first_nonempty(env_map, spec.auth_pass_envs)
        if bool(username) != bool(password):
            raise ValueError(
                f"Incomplete basic-auth credentials for {name}: provide both username and password env vars."
            )

        targets.append(
            ResolvedTarget(
                name=name,
                url=url,
                landmark_selectors=spec.landmark_selectors,
                username=username,
                password=password,
            )
        )

    return targets


def _check_single_target_with_browser(
    browser: Any,
    target: ResolvedTarget,
    screenshot_path: Path,
    timeout_ms: int,
    wait_until: str,
) -> AppCheckResult:
    console_errors: list[str] = []
    page_errors: list[str] = []
    context_kwargs: dict[str, Any] = {"viewport": {"width": 1440, "height": 900}}
    if target.username and target.password:
        context_kwargs["http_credentials"] = {
            "username": target.username,
            "password": target.password,
        }

    context = browser.new_context(**context_kwargs)
    page = context.new_page()
    page.on(
        "console",
        lambda msg: console_errors.append(msg.text) if getattr(msg, "type", None) == "error" else None,
    )
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    status_code: int | None = None
    title = ""
    matched_landmark: str | None = None
    saved_screenshot: str | None = None
    error: str | None = None

    try:
        response = page.goto(target.url, wait_until=wait_until, timeout=timeout_ms)
        status_code = getattr(response, "status", None) if response is not None else None
        title = page.title() or ""

        if status_code != 200:
            error = f"Expected HTTP 200, got {status_code}"
        else:
            for selector in target.landmark_selectors:
                locator = page.locator(selector).first
                try:
                    if locator.is_visible():
                        matched_landmark = selector
                        break
                except Exception:  # noqa: S112  # best-effort; failure must not crash caller
                    continue

            body_text = ""
            try:
                body_text = (page.locator("body").inner_text() or "").strip()
            except Exception:
                body_text = ""

            if matched_landmark is None:
                error = f"No visible DOM landmark matched ({', '.join(target.landmark_selectors)})"
            elif not body_text:
                error = "Page rendered empty visible body text"
            elif console_errors:
                error = f"Uncaught console error(s): {console_errors[0]}"
            elif page_errors:
                error = f"Uncaught page error(s): {page_errors[0]}"
    except Exception as exc:
        error = str(exc)
    finally:
        try:
            screenshot_path.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(screenshot_path), full_page=True)
            saved_screenshot = str(screenshot_path)
        except Exception as shot_exc:
            if error is None:
                error = f"Screenshot failed: {shot_exc}"
        context.close()

    return AppCheckResult(
        name=target.name,
        url=target.url,
        ok=(error is None),
        status_code=status_code,
        title=title,
        matched_landmark=matched_landmark,
        console_errors=console_errors,
        page_errors=page_errors,
        screenshot_path=saved_screenshot,
        error=error,
    )


def _default_browser_runner(
    targets: Sequence[ResolvedTarget],
    output_dir: Path,
    timestamp: str,
    timeout_ms: int,
    wait_until: str,
) -> list[AppCheckResult]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Playwright is not installed on this WSL2/PC Python environment. "
            "Install it locally (e.g. `python3 -m pip install playwright && playwright install chromium`)."
        ) from exc

    results: list[AppCheckResult] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            for target in targets:
                shot = output_dir / f"{timestamp}_{target.name}.png"
                results.append(
                    _check_single_target_with_browser(
                        browser=browser,
                        target=target,
                        screenshot_path=shot,
                        timeout_ms=timeout_ms,
                        wait_until=wait_until,
                    )
                )
        finally:
            browser.close()
    return results


RunnerFn = Callable[[Sequence[ResolvedTarget], Path, str, int, str], list[AppCheckResult]]

_CODE_FENCE_RE = re.compile(r"^```(?:[a-zA-Z0-9_-]+)?\s*\n?(.*?)\n?```$", re.DOTALL)


def _strip_markdown_fence(text: str) -> str:
    stripped = text.strip()
    match = _CODE_FENCE_RE.match(stripped)
    return match.group(1).strip() if match else stripped

def _call_vision_grader(
    screenshot_path: Path,
    app_name: str,
    base_url: str,
    model: str,
    api_key: str,
    timeout_s: int = VISION_TIMEOUT_S,
) -> VisionVerdict:
    """Send screenshot to OpenAI-compatible vision endpoint and parse verdict."""
    image_bytes = screenshot_path.read_bytes()
    image_b64 = base64.b64encode(image_bytes).decode("ascii")
    data_url = f"data:image/png;base64,{image_b64}"

    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "You are a UI quality grader. Look at this screenshot and "
                            "check for: blank renders, clipped/overlapping text, "
                            "off-screen primary controls, visible error banners. "
                            "Respond with strict JSON only: "
                            '{"verdict": "PASS" or "FAIL", "summary": "...", "findings": [...]}'
                        ),
                    },
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
        "max_tokens": 512,
    }

    url = base_url.rstrip("/") + "/chat/completions"
    req = urllib.request.Request(  # noqa: S310  # internal https URL, explicit timeout
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return VisionVerdict(
            name=app_name,
            verdict="FAIL",
            summary=f"HTTP {exc.code} from vision endpoint",
            error=str(exc),
        )
    except urllib.error.URLError as exc:
        return VisionVerdict(
            name=app_name,
            verdict="FAIL",
            summary="Network error calling vision endpoint",
            error=str(exc),
        )

    try:
        data = json.loads(body)
        content_text = data["choices"][0]["message"]["content"]
        if isinstance(content_text, str):
            content_text = _strip_markdown_fence(content_text)
        verdict_data = json.loads(content_text)
        verdict = str(verdict_data.get("verdict", "FAIL")).upper()
        summary = str(verdict_data.get("summary", ""))
        findings = verdict_data.get("findings", [])
        return VisionVerdict(
            name=app_name,
            verdict=verdict if verdict in ("PASS", "FAIL") else "FAIL",
            summary=summary,
            findings=findings if isinstance(findings, list) else [],
        )
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        return VisionVerdict(
            name=app_name,
            verdict="FAIL",
            summary=f"Malformed vision response: {exc}",
            error=str(exc),
        )


def _run_vision_grading(
    results: list[AppCheckResult],
    base_url: str,
    model: str,
    api_key: str,
) -> list[VisionVerdict]:
    """Run vision grading on all results that have screenshots."""
    verdicts: list[VisionVerdict] = []
    for res in results:
        if not res.screenshot_path:
            continue
        shot = Path(res.screenshot_path)
        if not shot.is_file():
            continue
        verdicts.append(_call_vision_grader(shot, res.name, base_url, model, api_key))
    return verdicts




def run_verification(
    app_names: Sequence[str],
    output_dir: Path,
    timeout_ms: int = 15000,
    wait_until: str = "networkidle",
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
    runner: RunnerFn | None = None,
    timestamp: str | None = None,
    vision: bool = False,
    vision_model: str = VISION_DEFAULT_MODEL,
    vision_base_url: str = VISION_DEFAULT_BASE_URL,
) -> dict[str, Any]:
    """Resolve targets and run (or dry-run) headless UI verification."""
    targets = resolve_targets(app_names, env=env)
    ts = timestamp or datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")

    if dry_run:
        return {
            "dry_run": True,
            "timestamp": ts,
            "output_dir": str(output_dir),
            "targets": [
                {
                    "name": t.name,
                    "url": t.url,
                    "basic_auth": bool(t.username and t.password),
                    "landmark_selectors": list(t.landmark_selectors),
                }
                for t in targets
            ],
            "passed": True,
        }

    active_runner = runner or _default_browser_runner
    results = active_runner(targets, output_dir, ts, timeout_ms, wait_until)
    passed = bool(results) and all(r.ok for r in results)

    vision_verdicts: list[dict] = []
    if vision:
        api_key = (env if env is not None else os.environ).get(VISION_API_KEY_ENV, "").strip()
        if not api_key:
            vision_verdicts = [{"error": f"Missing {VISION_API_KEY_ENV} env var"}]
            passed = False
        else:
            for v in _run_vision_grading(results, vision_base_url, vision_model, api_key):
                vision_verdicts.append(asdict(v))
            if any(v.get("verdict") == "FAIL" for v in vision_verdicts):
                passed = False

    report: dict[str, Any] = {
        "dry_run": False,
        "timestamp": ts,
        "output_dir": str(output_dir),
        "passed": passed,
        "results": [asdict(r) for r in results],
    }
    if vision:
        report["vision"] = vision_verdicts
    return report


def _parse_apps(raw_apps: Sequence[str] | None) -> list[str]:
    if not raw_apps:
        return [spec.name for spec in APP_SPECS]
    parsed: list[str] = []
    for item in raw_apps:
        for part in item.split(","):
            name = part.strip()
            if name and name not in parsed:
                parsed.append(name)
    return parsed


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="verify-pi-ui.py",
        description="WSL2/PC headless-browser smoke & screenshot verification for Pi web UIs.",
    )
    parser.add_argument(
        "--app",
        action="append",
        dest="apps",
        help=f"App(s) to check (repeatable or comma-separated; default: all {len(APP_SPECS)} Pi web UIs).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(".ui-smoke"),
        help="Directory for timestamped screenshots (default: .ui-smoke).",
    )
    parser.add_argument(
        "--timeout-ms",
        type=int,
        default=15000,
        help="Per-page navigation timeout in milliseconds (default: 15000).",
    )
    parser.add_argument(
        "--wait-until",
        choices=("load", "domcontentloaded", "networkidle"),
        default="networkidle",
        help="Playwright navigation readiness condition (default: networkidle).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate env vars and print resolved targets without launching a browser.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON summary.",
    )
    parser.add_argument(
        "--vision",
        action="store_true",
        help="Enable opt-in multimodal screenshot grading via OpenAI-compatible vision endpoint.",
    )
    parser.add_argument(
        "--vision-model",
        default=VISION_DEFAULT_MODEL,
        help=f"Vision model to use (default: {VISION_DEFAULT_MODEL}).",
    )
    parser.add_argument(
        "--vision-base-url",
        default=VISION_DEFAULT_BASE_URL,
        help=f"OpenAI-compatible base URL (default: {VISION_DEFAULT_BASE_URL}).",
    )
    args = parser.parse_args(argv)

    app_names = _parse_apps(args.apps)
    try:
        report = run_verification(
            app_names=app_names,
            output_dir=args.output_dir,
            timeout_ms=args.timeout_ms,
            wait_until=args.wait_until,
            dry_run=args.dry_run,
            vision=args.vision,
            vision_model=args.vision_model,
            vision_base_url=args.vision_base_url,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json_output:
        print(json.dumps(report, indent=2))
    elif report["dry_run"]:
        for item in report["targets"]:
            auth_note = " (basic-auth)" if item["basic_auth"] else ""
            print(f"[DRY-RUN] {item['name']}: {item['url']}{auth_note}")
    else:
        for res in report["results"]:
            status = "PASS" if res["ok"] else "FAIL"
            detail = (
                f"HTTP {res['status_code']}, landmark={res['matched_landmark']}"
                if res["ok"]
                else (res["error"] or "failed")
            )
            shot = res.get("screenshot_path") or "(none)"
            print(f"[{status}] {res['name']} ({res['url']}): {detail} | screenshot={shot}")

        if "vision" in report:
            for v in report["vision"]:
                if v.get("error"):
                    print(f"[VISION ERROR] {v['error']}")
                else:
                    vstatus = "PASS" if v.get("verdict") == "PASS" else "FAIL"
                    print(f"[VISION {vstatus}] {v.get('name', '?')}: {v.get('summary', '')}")

    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
