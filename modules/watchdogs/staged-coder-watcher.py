#!/usr/bin/env python3
"""Zero-token Layer 1 staged-coder completion watcher with Telegram notifications."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import http.client
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

DEFAULT_WSL_RUN = "/run/current-system/sw/bin/wsl-run"
DEFAULT_STATE_FILE = Path("/var/lib/hermes/state/staged-coder-watcher.json")
TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled"})
STALE_CUTOFF_SECS = 6 * 3600
MAX_NOTIFIED_JOBS = 50
SUBPROCESS_TIMEOUT_SECS = 15
TELEGRAM_TIMEOUT_SECS = 15


def _now_utc() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _iso_utc(ts: dt.datetime) -> str:
    return ts.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_datetime(value: Any) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def _read_credential(name: str) -> str:
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
    if not cred_dir:
        return ""
    path = Path(cred_dir) / name
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(content)
            fh.flush()
        os.chmod(tmp_path, 0o640)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
        raise


def poll_staged_status(
    wsl_run: str,
    job_id: str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Poll WSL2 staged-status via wsl-run without shell expansion."""
    cmd = [wsl_run, "staged-status"]
    if job_id is not None:
        cmd.append(job_id)

    try:
        proc = subprocess.run(  # noqa: S603  # fixed wsl-run command, shell=False
            cmd,
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT_SECS,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired:
        target = f" for {job_id}" if job_id else ""
        print(
            f"staged-coder-watcher: wsl-run staged-status timed out{target}; treating PC as offline",
            file=sys.stderr,
        )
        return ("offline", None)

    stderr_lower = proc.stderr.lower()
    if proc.returncode == 255:
        target = f" for {job_id}" if job_id else ""
        print(
            f"staged-coder-watcher: wsl-run staged-status returned 255{target}; treating PC as offline",
            file=sys.stderr,
        )
        return ("offline", None)

    if proc.returncode == 126:
        if job_id is None and "no staged-coder jobs found" in stderr_lower:
            return ("empty", None)
        if job_id is not None and "unknown job_id" in stderr_lower:
            return ("unknown", None)

    if proc.returncode != 0:
        msg = (
            f"staged-coder-watcher: wsl-run staged-status failed "
            f"(rc={proc.returncode}): {proc.stderr.strip()}"
        )
        print(msg, file=sys.stderr)
        raise RuntimeError(msg)

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        msg = f"staged-coder-watcher: invalid JSON from staged-status: {exc}"
        print(msg, file=sys.stderr)
        raise RuntimeError(msg) from None

    if not isinstance(payload, dict):
        msg = "staged-coder-watcher: staged-status payload must be a JSON object"
        print(msg, file=sys.stderr)
        raise RuntimeError(msg)

    return ("ok", payload)


def send_telegram_alert(
    bot_token: str,
    chat_id: str,
    text: str,
    *,
    timeout: int = TELEGRAM_TIMEOUT_SECS,
) -> None:
    """Send a zero-token Telegram alert without leaking the bot token on error."""
    endpoint = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    body = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(endpoint, data=body, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout):  # noqa: S310  # fixed https URL, explicit timeout
            return
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Telegram API HTTP {exc.code}: {exc.reason}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Telegram API connection error: {exc.reason}") from None
    except (OSError, http.client.HTTPException) as exc:
        raise RuntimeError(f"Telegram API I/O error: {exc}") from None


def format_notification(job: Mapping[str, Any]) -> str:
    """Render plain-text Telegram notification for a terminal staged-coder job."""
    job_id = str(job.get("job_id") or "unknown")
    state = str(job.get("state") or "unknown")
    stage = str(job.get("stage") or "unknown")
    repo = str(job.get("repo") or "unknown")
    branch = str(job.get("branch") or "unknown")
    issue = job.get("issue")
    elapsed_s = job.get("elapsed_s")
    exit_code = job.get("exit_code")
    pr_url = str(job.get("pr_url") or "").strip()

    lines = [
        f"[staged-coder] {job_id}: {state}",
        f"stage: {stage}",
        f"repo: {repo}",
        f"branch: {branch}",
        f"issue: {issue if issue is not None else 'none'}",
        f"elapsed_s: {elapsed_s if elapsed_s is not None else 'unknown'}",
        f"exit_code: {exit_code if exit_code is not None else 'unknown'}",
    ]
    if pr_url:
        lines.append(f"pr_url: {pr_url}")

    if state == "succeeded":
        next_line = "Next: wsl-run pr-checks"
    elif state == "failed":
        next_line = f"Next: wsl-run staged-logs {job_id} 100"
    else:
        next_line = "Next: wsl-run status"
    lines.append(next_line)
    return "\n".join(lines)


def _new_state(now_iso: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "initialized_at": now_iso,
        "active_jobs": {},
        "notified_jobs": {},
    }


def _load_state(state_file: Path, now_iso: str) -> dict[str, Any]:
    if not state_file.exists():
        return _new_state(now_iso)
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _new_state(now_iso)
    if not isinstance(raw, dict):
        return _new_state(now_iso)
    active = raw.get("active_jobs")
    notified = raw.get("notified_jobs")
    return {
        "schema_version": 1,
        "initialized_at": str(raw.get("initialized_at") or now_iso),
        "active_jobs": dict(active) if isinstance(active, dict) else {},
        "notified_jobs": dict(notified) if isinstance(notified, dict) else {},
    }


def _prune_notified_jobs(notified_jobs: dict[str, Any]) -> dict[str, Any]:
    if len(notified_jobs) <= MAX_NOTIFIED_JOBS:
        return notified_jobs
    indexed = list(enumerate(notified_jobs.items()))
    indexed.sort(
        key=lambda item: (
            str(item[1][1].get("notified_at", "")) if isinstance(item[1][1], dict) else "",
            item[0],
        )
    )
    kept = indexed[-MAX_NOTIFIED_JOBS:]
    return {job_id: meta for _, (job_id, meta) in kept}


def _persist_state(state_file: Path, state: dict[str, Any]) -> None:
    state["notified_jobs"] = _prune_notified_jobs(state["notified_jobs"])
    _atomic_write(state_file, json.dumps(state, indent=2, sort_keys=True) + "\n")


def run_tick(
    *,
    wsl_run: str = DEFAULT_WSL_RUN,
    state_file: Path = DEFAULT_STATE_FILE,
    dry_run: bool = False,
    now: dt.datetime | None = None,
) -> int:
    """Execute one watcher poll cycle and return process exit code."""
    now_dt = _now_utc() if now is None else now.astimezone(dt.UTC)
    now_iso = _iso_utc(now_dt)

    try:
        status, latest = poll_staged_status(wsl_run)
    except RuntimeError:
        return 1

    if status == "offline":
        return 0

    cold_start = not state_file.exists()
    if status == "empty":
        if cold_start and not dry_run:
            _persist_state(state_file, _new_state(now_iso))
        return 0

    if latest is None:
        return 1
    latest_id = str(latest.get("job_id") or "").strip()
    if not latest_id:
        print("staged-coder-watcher: staged-status payload missing job_id", file=sys.stderr)
        return 1

    state = _load_state(state_file, now_iso)
    active_jobs: dict[str, Any] = state["active_jobs"]
    notified_jobs: dict[str, Any] = state["notified_jobs"]

    if cold_start:
        latest_state = str(latest.get("state") or "")
        if latest_state in TERMINAL_STATES:
            notified_jobs[latest_id] = {
                "state": latest_state,
                "seeded": True,
                "notified_at": now_iso,
            }
        else:
            active_jobs[latest_id] = dict(latest)
        if not dry_run:
            _persist_state(state_file, state)
        return 0

    candidates: list[dict[str, Any]] = []
    for prev_id in list(active_jobs):
        if prev_id == latest_id:
            continue
        try:
            prev_status, prev_payload = poll_staged_status(wsl_run, prev_id)
        except RuntimeError:
            return 1
        if prev_status == "offline":
            continue
        if prev_status == "unknown":
            active_jobs.pop(prev_id, None)
            continue
        if prev_status == "ok" and prev_payload is not None:
            candidates.append(prev_payload)

    candidates.append(latest)

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip() or _read_credential(
        "telegram_chat_id"
    )

    for job in candidates:
        job_id = str(job.get("job_id") or "").strip()
        if not job_id:
            continue
        job_state = str(job.get("state") or "")
        if job_state not in TERMINAL_STATES:
            active_jobs[job_id] = dict(job)
            continue

        if job_id in notified_jobs:
            active_jobs.pop(job_id, None)
            continue

        finished_dt = _parse_iso_datetime(job.get("finished_at"))
        if finished_dt is not None and (now_dt - finished_dt).total_seconds() > STALE_CUTOFF_SECS:
            notified_jobs[job_id] = {
                "state": job_state,
                "stale": True,
                "notified_at": now_iso,
            }
            active_jobs.pop(job_id, None)
            continue

        if dry_run:
            print(f"staged-coder-watcher: [dry-run] would notify Telegram for {job_id} ({job_state})")
            continue

        if not bot_token or not chat_id:
            print(
                f"staged-coder-watcher: missing TELEGRAM_BOT_TOKEN or telegram_chat_id; "
                f"cannot notify for {job_id}",
                file=sys.stderr,
            )
            return 1

        try:
            send_telegram_alert(bot_token, chat_id, format_notification(job))
        except RuntimeError as exc:
            print(
                f"staged-coder-watcher: failed to notify Telegram for {job_id}: {exc}",
                file=sys.stderr,
            )
            return 1

        notified_jobs[job_id] = {
            "state": job_state,
            "notified_at": now_iso,
        }
        active_jobs.pop(job_id, None)

    if not dry_run:
        _persist_state(state_file, state)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Zero-token Layer 1 staged-coder completion watcher."
    )
    parser.add_argument("--wsl-run", default=DEFAULT_WSL_RUN)
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE_FILE)
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run_tick(
        wsl_run=args.wsl_run,
        state_file=args.state_file,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    raise SystemExit(main())
