#!/usr/bin/env python3
"""Zero-token, read-only self-triage CLI for local PC LLM endpoints.

Classifies local inference state into:
- ok: PC online, /v1/models returns >= 1 model (and optional --probe-chat streams)
- pc_offline: wake-pc --status indicates the PC is offline
- port_refused: PC online, but endpoint refused/failed /v1/models
- models_empty: /v1/models returned HTTP 200 with 0 loaded models
- chat_stalled: /v1/models succeeded, but --probe-chat stalled or errored

Never prints raw Tailscale IPs, private LAN IPs, or API keys.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

STATUS_OK = "ok"
STATUS_PC_OFFLINE = "pc_offline"
STATUS_PORT_REFUSED = "port_refused"
STATUS_MODELS_EMPTY = "models_empty"
STATUS_CHAT_STALLED = "chat_stalled"

_REDACT_IP_RE = re.compile(
    r"(?:100\.(?:6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]+\.[0-9]+)"
    r"|(?:192\.168\.[0-9]+\.[0-9]+)"
    r"|(?:10\.[0-9]+\.[0-9]+\.[0-9]+)"
)
_REDACT_KEY_RE = re.compile(r"(?:sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._-]+)")


@dataclass
class EndpointResult:
    name: str
    port: int
    status: str
    http_status: int | None
    latency_ms: int
    models_count: int
    models: list[str]
    probe_chat: str | None
    detail: str


def redact_text(text: str, extra_secrets: list[str] | tuple[str, ...] = ()) -> str:
    """Strip any IPs, URLs, or API keys from diagnostic text."""
    out = text
    for secret in sorted((s for s in extra_secrets if s), key=len, reverse=True):
        out = out.replace(secret, "<redacted>")
    out = _REDACT_IP_RE.sub("<redacted-ip>", out)
    out = _REDACT_KEY_RE.sub("<redacted-key>", out)
    return out


def load_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines from a SOPS-rendered env file."""
    env: dict[str, str] = {}
    text = path.read_text(encoding="utf-8")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            env[key] = val
    return env


def _normalize_v1_base(url: str) -> str:
    clean = url.strip().rstrip("/")
    if not clean.endswith("/v1"):
        clean = f"{clean}/v1"
    return clean


def _extract_port(url: str, default_port: int) -> int:
    parsed = urllib.parse.urlparse(url)
    return parsed.port if parsed.port is not None else default_port


def _extract_host(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    return parsed.hostname or ""


def check_pc_online(wake_pc_cmd: str | None, timeout: float) -> tuple[bool, str]:
    """Run read-only `wake-pc --status` with a bounded timeout."""
    cmd = wake_pc_cmd or shutil.which("wake-pc")
    if not cmd:
        default_path = Path("/run/current-system/sw/bin/wake-pc")
        if default_path.is_file():
            cmd = str(default_path)

    if not cmd:
        return True, "wake-pc not found on PATH; skipping SSH pre-check"

    try:
        proc = subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
            [cmd, "--status"],
            capture_output=True,
            text=True,
            timeout=min(timeout, 5.0),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "wake-pc --status timed out"
    except OSError as exc:
        return False, f"wake-pc --status failed to execute: {exc}"

    if proc.returncode == 0:
        return True, "PC is awake (SSH reachable)"
    msg = (proc.stdout or proc.stderr or "PC is offline").strip()
    return False, msg


def _build_headers(api_key: str | None) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _probe_models(
    base_url: str,
    api_key: str | None,
    timeout: float,
    secrets: list[str],
) -> tuple[str, int | None, int, list[str], str]:
    url = f"{_normalize_v1_base(base_url)}/models"
    req = urllib.request.Request(url, headers=_build_headers(api_key), method="GET")  # noqa: S310  # internal https URL, explicit timeout
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310  # internal https URL, explicit timeout
            http_status = int(resp.status)
            body = resp.read(262144).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        return (
            STATUS_PORT_REFUSED,
            int(exc.code),
            latency_ms,
            [],
            redact_text(f"GET /v1/models returned HTTP {exc.code}", secrets),
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        reason = getattr(exc, "reason", exc)
        return (
            STATUS_PORT_REFUSED,
            None,
            latency_ms,
            [],
            redact_text(f"GET /v1/models failed: {reason}", secrets),
        )

    latency_ms = int((time.monotonic() - started) * 1000)
    if http_status != 200:
        return (
            STATUS_PORT_REFUSED,
            http_status,
            latency_ms,
            [],
            f"GET /v1/models returned HTTP {http_status}",
        )

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        return (
            STATUS_PORT_REFUSED,
            http_status,
            latency_ms,
            [],
            f"GET /v1/models invalid JSON: {exc}",
        )

    raw_data = payload.get("data")
    if not isinstance(raw_data, list):
        raw_data = []
    models = [
        str(item["id"])
        for item in raw_data
        if isinstance(item, dict) and item.get("id")
    ]
    if not models:
        return (
            STATUS_MODELS_EMPTY,
            http_status,
            latency_ms,
            [],
            "GET /v1/models returned 0 loaded models",
        )
    return (
        STATUS_OK,
        http_status,
        latency_ms,
        models,
        f"{len(models)} model(s) loaded",
    )


def _probe_chat_stream(
    base_url: str,
    model_id: str,
    api_key: str | None,
    timeout: float,
    secrets: list[str],
) -> tuple[bool, str]:
    """Send a bounded 8-token streaming probe to verify chat completions do not stall."""
    url = f"{_normalize_v1_base(base_url)}/chat/completions"
    payload = json.dumps(
        {
            "model": model_id,
            "messages": [{"role": "user", "content": "Reply with OK."}],
            "max_tokens": 8,
            "stream": True,
        }
    ).encode("utf-8")
    headers = _build_headers(api_key)
    headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")  # noqa: S310  # internal https URL, explicit timeout

    deadline = time.monotonic() + timeout
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310  # internal https URL, explicit timeout
            if int(resp.status) != 200:
                return False, f"POST /v1/chat/completions returned HTTP {resp.status}"
            while time.monotonic() < deadline:
                raw_line = resp.readline(16384)
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                data_part = line[5:].strip()
                if data_part == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_part)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    delta = choices[0].get("delta") or {}
                    if delta.get("content") or delta.get("reasoning_content") or choices[0].get("text"):
                        return True, "stream chunk received"
            return False, f"chat stream stalled (no token chunk within {timeout:.1f}s)"
    except urllib.error.HTTPError as exc:
        return False, redact_text(f"POST /v1/chat/completions HTTP {exc.code}", secrets)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return False, redact_text(f"chat probe failed: {reason}", secrets)


def check_endpoint(
    name: str,
    url: str,
    default_port: int,
    api_key: str | None,
    models_timeout: float,
    chat_timeout: float,
    probe_chat: bool,
    secrets: list[str],
) -> EndpointResult:
    port = _extract_port(url, default_port)
    status, http_status, latency_ms, models, detail = _probe_models(
        url, api_key, models_timeout, secrets
    )
    chat_state: str | None = None

    if status == STATUS_OK and probe_chat:
        chat_ok, chat_detail = _probe_chat_stream(
            url, models[0], api_key, chat_timeout, secrets
        )
        if chat_ok:
            chat_state = "ok"
            detail = f"{detail}; {chat_detail}"
        else:
            status = STATUS_CHAT_STALLED
            chat_state = "stalled"
            detail = chat_detail

    return EndpointResult(
        name=name,
        port=port,
        status=status,
        http_status=http_status,
        latency_ms=latency_ms,
        models_count=len(models),
        models=models[:5],
        probe_chat=chat_state,
        detail=redact_text(detail, secrets),
    )


def _overall_classification(pc_online: bool, results: list[EndpointResult]) -> str:
    if not pc_online:
        return STATUS_PC_OFFLINE
    if not results:
        return STATUS_PORT_REFUSED
    if all(r.status == STATUS_OK for r in results):
        return STATUS_OK
    priority = (
        STATUS_CHAT_STALLED,
        STATUS_MODELS_EMPTY,
        STATUS_PORT_REFUSED,
        STATUS_PC_OFFLINE,
    )
    statuses = {r.status for r in results}
    for cand in priority:
        if cand in statuses:
            return cand
    return STATUS_PORT_REFUSED


def _action_hint(overall: str) -> str:
    hints = {
        STATUS_OK: "Local inference is healthy.",
        STATUS_PC_OFFLINE: "PC is offline; run `wake-pc` if approved or fall back to cloud/OpenRouter.",
        STATUS_PORT_REFUSED: "PC is online but local inference port refused/timed out; fall back to cloud/OpenRouter and report.",
        STATUS_MODELS_EMPTY: "Endpoint is listening but has 0 models loaded; load a model on PC or fall back to cloud/OpenRouter.",
        STATUS_CHAT_STALLED: "Endpoint listed models but chat completion stalled; fall back to cloud/OpenRouter and report to operator.",
    }
    return hints.get(overall, "Local inference degraded; fall back to cloud/OpenRouter.")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="local-llm-status",
        description="Zero-token, read-only local PC LLM health triage.",
    )
    parser.add_argument(
        "--models",
        action="store_true",
        default=True,
        help="Check GET /v1/models (default, zero-token).",
    )
    parser.add_argument(
        "--probe-chat",
        action="store_true",
        help="Run a bounded 8-token streaming POST /v1/chat/completions probe when models are loaded.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=5.0,
        help="Timeout in seconds for wake-pc and GET /v1/models (default: 5.0).",
    )
    parser.add_argument(
        "--chat-timeout",
        type=float,
        default=10.0,
        help="Timeout in seconds for --probe-chat streaming check (default: 10.0).",
    )
    parser.add_argument(
        "--endpoint",
        choices=("all", "llm-arbiter", "lmstudio-local"),
        default="all",
        help="Which endpoint(s) to check (default: all).",
    )
    parser.add_argument(
        "--env-file",
        default=os.environ.get("LOCAL_LLM_STATUS_ENV", ""),
        help="Path to SOPS-rendered env file (defaults to $LOCAL_LLM_STATUS_ENV).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    env_values = dict(os.environ)
    if args.env_file:
        env_path = Path(args.env_file)
        if not env_path.is_file() or not os.access(env_path, os.R_OK):
            msg = f"ERROR: Cannot read env file {args.env_file} (check sops-nix permissions)."
            if args.json:
                print(json.dumps({"status": "error", "detail": msg}))
            else:
                print(msg, file=sys.stderr)
            return 2
        file_env = load_env_file(env_path)
        for k, v in file_env.items():
            env_values.setdefault(k, v)

    strata_url = env_values.get("STRATA_ARBITER_URL", "").strip()
    lmstudio_url = env_values.get("LMSTUDIO_URL", "").strip()
    strata_key = env_values.get("STRATA_API_KEY", "").strip() or None
    lmstudio_key = env_values.get("LMSTUDIO_API_KEY", "").strip() or None
    pc_ip = env_values.get("PC_TAILSCALE_IP", "").strip()
    wake_pc_cmd = env_values.get("WAKE_PC_CMD", "").strip() or None

    secrets = [
        s
        for s in (
            strata_url,
            lmstudio_url,
            _extract_host(strata_url) if strata_url else "",
            _extract_host(lmstudio_url) if lmstudio_url else "",
            strata_key or "",
            lmstudio_key or "",
            pc_ip,
        )
        if s
    ]

    targets: list[tuple[str, str, int, str | None]] = []
    if args.endpoint in ("all", "llm-arbiter") and strata_url:
        targets.append(("llm-arbiter", strata_url, 8081, strata_key))
    if args.endpoint in ("all", "lmstudio-local") and lmstudio_url:
        targets.append(("lmstudio-local", lmstudio_url, 1234, lmstudio_key))

    if not targets:
        msg = "ERROR: No local LLM endpoints configured (STRATA_ARBITER_URL / LMSTUDIO_URL missing)."
        if args.json:
            print(json.dumps({"status": "error", "detail": msg}))
        else:
            print(msg, file=sys.stderr)
        return 2

    pc_online, pc_detail = check_pc_online(wake_pc_cmd, args.timeout)
    pc_detail_redacted = redact_text(pc_detail, secrets)

    results: list[EndpointResult] = []
    if not pc_online:
        for name, url, default_port, _ in targets:
            results.append(
                EndpointResult(
                    name=name,
                    port=_extract_port(url, default_port),
                    status=STATUS_PC_OFFLINE,
                    http_status=None,
                    latency_ms=0,
                    models_count=0,
                    models=[],
                    probe_chat=None,
                    detail=pc_detail_redacted,
                )
            )
    else:
        for name, url, default_port, api_key in targets:
            results.append(
                check_endpoint(
                    name=name,
                    url=url,
                    default_port=default_port,
                    api_key=api_key,
                    models_timeout=args.timeout,
                    chat_timeout=args.chat_timeout,
                    probe_chat=args.probe_chat,
                    secrets=secrets,
                )
            )

    overall = _overall_classification(pc_online, results)
    hint = _action_hint(overall)

    if args.json:
        report = {
            "status": overall,
            "pc_online": pc_online,
            "pc_detail": pc_detail_redacted,
            "probe_chat": bool(args.probe_chat),
            "hint": hint,
            "endpoints": {r.name: asdict(r) for r in results},
        }
        print(json.dumps(report, indent=2))
    else:
        print(f"pc: {'online' if pc_online else 'offline'} ({pc_detail_redacted})")
        for r in results:
            chat_info = f", probe_chat={r.probe_chat}" if r.probe_chat is not None else ""
            print(
                f"{r.name} (:{r.port}): {r.status} "
                f"[models={r.models_count}, latency={r.latency_ms}ms{chat_info}] - {r.detail}"
            )
        print(f"overall: {overall} — {hint}")

    return 0 if overall == STATUS_OK else 1


if __name__ == "__main__":
    sys.exit(main())
