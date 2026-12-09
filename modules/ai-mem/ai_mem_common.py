#!/usr/bin/env python3
"""Shared helpers for the Phase 3 Drive <-> Supermemory sync pipeline."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import subprocess
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

BASE_DIR = Path.home() / ".local" / "ai-memory"
STATE_DIR = BASE_DIR / ".state"
PROCESSED_DIR = BASE_DIR / "processed"
PUBLISHED_DIR = BASE_DIR / "published"

FOLDERS_JSON_PATH = STATE_DIR / "folders.json"
INGESTED_DB_PATH = STATE_DIR / "ingested.db"
MANIFEST_JSON_PATH = STATE_DIR / "manifest.json"
SYNC_LOCK_PATH = STATE_DIR / "sync.lock"

GOG_BIN = str(Path.home() / ".local" / "bin" / "gog")
KEYRING_PASS_PATH = Path.home() / ".config" / "gogcli" / "keyring_password"
CLIENT_ENV_PATH = Path.home() / ".config" / "supermemory" / "client.env"
PDFTOTEXT_BIN = "/usr/bin/pdftotext"

FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
SHORTCUT_MIME_TYPE = "application/vnd.google-apps.shortcut"
REQUIRED_FOLDERS = ("root", "inbox", "processed", "published")


def utc_now() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(UTC)


def utc_now_iso() -> str:
    """Return the current UTC timestamp formatted as RFC3339."""
    return utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_rfc3339_utc(ts: str) -> datetime:
    """Parse an RFC3339 timestamp string into a timezone-aware UTC datetime."""
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def build_gog_env() -> dict[str, str]:
    """Build subprocess env with GOG_KEYRING_PASSWORD from the keyring file."""
    if not KEYRING_PASS_PATH.exists():
        raise RuntimeError(f"Missing gog keyring password file: {KEYRING_PASS_PATH}")
    env = os.environ.copy()
    env["GOG_KEYRING_PASSWORD"] = KEYRING_PASS_PATH.read_text(encoding="utf-8").strip()
    return env


def run_gog(
    args: list[str],
    env: dict[str, str] | None = None,
    *,
    parse_json: bool = True,
    timeout: int = 120,
) -> Any:
    """Run gog with --no-input and DEVNULL stdin, optionally parsing JSON stdout."""
    cmd = [GOG_BIN, *args, "--no-input"]
    proc_env = env if env is not None else build_gog_env()
    proc = subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
        cmd,
        env=proc_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        raise RuntimeError(
            f"gog command failed (exit {proc.returncode}): {' '.join(args)}"
            + (f" | stderr: {stderr}" if stderr else "")
        )
    if not parse_json:
        return proc.stdout
    stdout = proc.stdout.strip()
    if not stdout:
        return None
    return json.loads(stdout)


def extract_ls_entries(payload: Any) -> list[dict[str, Any]]:
    """Normalize gog drive ls JSON output into a list of entry dicts."""
    if payload is None:
        return []
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("files", "items", "results"):
            val = payload.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
    raise RuntimeError(f"Unexpected gog drive ls JSON shape: {type(payload).__name__}")


def gog_drive_ls_all(
    parent_id: str | None = None,
    query: str | None = None,
    extra_args: list[str] | None = None,
    env: dict[str, str] | None = None,
    max_per_page: int = 100,
) -> list[dict[str, Any]]:
    """List all Drive entries matching parent/query across nextPageToken pages."""
    entries: list[dict[str, Any]] = []
    page_token: str | None = None
    seen_tokens: set[str] = set()

    while True:
        args = ["drive", "ls"]
        if parent_id is not None:
            args.extend(["--parent", parent_id])
        if query is not None:
            args.extend(["--query", query])
        if extra_args:
            args.extend(extra_args)
        args.extend(["--max", str(max_per_page), "--json"])
        if page_token:
            args.extend(["--page", page_token])

        payload = run_gog(args, env=env, parse_json=True)
        entries.extend(extract_ls_entries(payload))

        next_token = ""
        if isinstance(payload, dict):
            raw_token = payload.get("nextPageToken")
            if isinstance(raw_token, str):
                next_token = raw_token.strip()
        if not next_token or next_token in seen_tokens:
            break
        seen_tokens.add(next_token)
        page_token = next_token

    return entries


def load_client_env(path: Path = CLIENT_ENV_PATH) -> dict[str, str]:
    """Load Supermemory client config without exposing secrets in errors."""
    if not path.exists():
        raise RuntimeError(f"Missing Supermemory client config: {path}")
    config: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        config[key] = val

    required = (
        "SUPERMEMORY_BASE_URL",
        "SUPERMEMORY_API_KEY",
        "SUPERMEMORY_CONTAINER_TAG",
    )
    missing = [k for k in required if not config.get(k)]
    if missing:
        raise RuntimeError(
            f"Missing required key(s) in {path}: {', '.join(missing)}"
        )
    config["SUPERMEMORY_BASE_URL"] = config["SUPERMEMORY_BASE_URL"].rstrip("/")
    return config


def write_text_atomic(path: Path, content: str) -> None:
    """Write UTF-8 text atomically via mkstemp + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def write_json_atomic(path: Path, data: Any) -> None:
    """Write JSON atomically via mkstemp + fsync + os.replace."""
    write_text_atomic(path, json.dumps(data, indent=2) + "\n")


def _select_live_folder(
    entries: list[dict[str, Any]],
    name: str,
    preferred_id: str | None = None,
) -> str | None:
    """Pick a non-trashed folder ID matching exact name, preferring cached ID."""
    matches = [
        entry
        for entry in entries
        if entry.get("mimeType") == FOLDER_MIME_TYPE
        and entry.get("name") == name
        and not entry.get("trashed", False)
        and isinstance(entry.get("id"), str)
        and entry["id"]
    ]
    if not matches:
        return None
    if preferred_id:
        for entry in matches:
            if entry["id"] == preferred_id:
                return preferred_id
    return str(matches[0]["id"])


def verify_drive_folders(
    env: dict[str, str] | None = None,
) -> dict[str, dict[str, str]]:
    """Re-verify AI-Memory root and child folders against live Drive."""
    proc_env = env if env is not None else build_gog_env()
    cached: dict[str, dict[str, str]] = {}
    if FOLDERS_JSON_PATH.exists():
        loaded = json.loads(FOLDERS_JSON_PATH.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            cached = loaded

    root_payload = run_gog(
        [
            "drive",
            "ls",
            "--query",
            'name = "AI-Memory"',
            "--no-all-drives",
            "--max",
            "20",
            "--json",
        ],
        env=proc_env,
        parse_json=True,
    )
    root_entries = extract_ls_entries(root_payload)
    cached_root_id = (cached.get("root") or {}).get("id")
    root_id = _select_live_folder(root_entries, "AI-Memory", cached_root_id)
    if not root_id:
        raise RuntimeError("Required Drive folder missing or trashed: AI-Memory")

    child_entries = gog_drive_ls_all(parent_id=root_id, env=proc_env)
    verified: dict[str, dict[str, str]] = {
        "root": {"id": root_id, "name": "AI-Memory"},
    }
    for key in ("inbox", "processed", "published"):
        cached_id = (cached.get(key) or {}).get("id")
        live_id = _select_live_folder(child_entries, key, cached_id)
        if not live_id:
            raise RuntimeError(
                f"Required Drive folder missing or trashed under AI-Memory: {key}"
            )
        verified[key] = {"id": live_id, "name": key}

    drifted = [
        key
        for key in REQUIRED_FOLDERS
        if (cached.get(key) or {}).get("id") != verified[key]["id"]
    ]
    if drifted or not FOLDERS_JSON_PATH.exists():
        if drifted:
            print(
                f"{utc_now_iso()} WARN folders.json drifted for {', '.join(drifted)}; rewriting",
                flush=True,
            )
        write_json_atomic(FOLDERS_JSON_PATH, verified)

    return verified


def acquire_sync_lock(lock_path: Path = SYNC_LOCK_PATH) -> int | None:
    """Acquire non-blocking exclusive flock on sync.lock; return fd or None if held."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except Exception:
        os.close(fd)
        raise
    return fd


def release_sync_lock(fd: int | None) -> None:
    """Unlock and close sync.lock fd without ever unlinking the lock file."""
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def sync_lock(lock_path: Path = SYNC_LOCK_PATH) -> Iterator[bool]:
    """Context manager yielding True if sync.lock was acquired, False if held."""
    fd = acquire_sync_lock(lock_path)
    try:
        yield fd is not None
    finally:
        release_sync_lock(fd)
