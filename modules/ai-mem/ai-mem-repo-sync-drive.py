#!/usr/bin/env python3
"""Mirror /var/lib/hermes/skills-mutable as a readable Markdown snapshot to Google Drive.

- Target Drive root folder: hermes-skills-mutable (never AI-Memory, never rclone)
- Output file: skills-mutable-snapshot.md (plain UTF-8 Markdown, no tarballs or git dumps)
- Fail-closed secret regex scan before any upload
- Writes freshness manifest to ~/.local/ai-memory/.state/skills-mutable-manifest.json
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

try:
    import ai_mem_common  # type: ignore

    GOG_BIN = getattr(ai_mem_common, "GOG_BIN", shutil.which("gog") or "gog")
    STATE_DIR = Path(
        getattr(ai_mem_common, "STATE_DIR", Path.home() / ".local/ai-memory/.state")
    )
except Exception:
    GOG_BIN = os.environ.get("GOG_BIN") or shutil.which("gog") or "gog"
    STATE_DIR = Path.home() / ".local/ai-memory/.state"

DEFAULT_SOURCE = Path("/var/lib/hermes/skills-mutable")
DRIVE_FOLDER = "hermes-skills-mutable"
SNAPSHOT_FILENAME = "skills-mutable-snapshot.md"
MANIFEST_FILENAME = "skills-mutable-manifest.json"
MAX_FILE_BYTES = 512 * 1024

EXCLUDED_DIRS = {
    ".git",
    "secrets",
    "__pycache__",
    ".pytest_cache",
    "node_modules",
    ".venv",
    "venv",
}
EXCLUDED_SUFFIXES = {
    ".key",
    ".pem",
    ".p12",
    ".pfx",
    ".kdbx",
    ".sqlite",
    ".sqlite3",
    ".db",
    ".pyc",
    ".pyo",
    ".so",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".pdf",
    ".zip",
    ".gz",
    ".xz",
    ".zst",
}

SECRET_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("github_classic_pat", re.compile(r"ghp_[A-Za-z0-9]{20,}")),
    ("github_fine_pat", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("openai_or_api_sk", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("age_secret_key", re.compile(r"AGE-" r"SECRET-KEY-[A-Z0-9]{20,}")),
    ("private_key_block", re.compile(r"BEGIN [A-Z0-9 ]*PRIVATE KEY")),
    ("sops_metadata", re.compile(r"^\s*sops:\s*$", re.MULTILINE)),
    ("bearer_token", re.compile(r"Bearer\s+[A-Za-z0-9._-]{20,}")),
]


def is_excluded(rel_path: Path) -> bool:
    for part in rel_path.parts:
        if part in EXCLUDED_DIRS:
            return True
    name = rel_path.name
    if name == ".env" or name.startswith(".env."):
        return True
    if rel_path.suffix.lower() in EXCLUDED_SUFFIXES:
        return True
    return False


def collect_text_files(source_dir: Path) -> list[tuple[Path, str]]:
    if not source_dir.exists() or not source_dir.is_dir():
        return []
    collected: list[tuple[Path, str]] = []
    for path in sorted(source_dir.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(source_dir)
        if is_excluded(rel):
            continue
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
            raw = path.read_bytes()
            if b"\x00" in raw:
                continue
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        collected.append((rel, text))
    return collected


def git_head_sha(source_dir: Path) -> str:
    if not (source_dir / ".git").exists():
        return "none"
    try:
        res = subprocess.run(
            ["git", "-C", str(source_dir), "rev-parse", "--short", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return res.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def render_snapshot(source_dir: Path, files: list[tuple[Path, str]], now_iso: str) -> str:
    head = git_head_sha(source_dir)
    lines = [
        "# Hermes `skills-mutable` Snapshot",
        "",
        f"- **Generated (UTC):** `{now_iso}`",
        f"- **Git HEAD:** `{head}`",
        f"- **Files included:** {len(files)}",
        "",
    ]
    for rel, content in files:
        lang = rel.suffix.lstrip(".").lower()
        if lang not in {"md", "py", "sh", "bash", "nix", "yaml", "yml", "json", "toml", "txt"}:
            lang = ""
        fence = "````" if "```" in content else "```"
        lines.append(f"## `{rel.as_posix()}`")
        lines.append("")
        lines.append(f"{fence}{lang}")
        lines.append(content.rstrip("\n"))
        lines.append(fence)
        lines.append("")
    return "\n".join(lines)


def scan_for_secrets(content: str) -> list[str]:
    hits: list[str] = []
    for rule_name, pattern in SECRET_RULES:
        if pattern.search(content):
            hits.append(rule_name)
    return hits


def run_gog(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [GOG_BIN, *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )


def ensure_drive_folder(folder_name: str) -> str:
    res = run_gog(
        [
            "drive",
            "ls",
            "--query",
            f"name='{folder_name}' and mimeType='application/vnd.google-apps.folder' and trashed=false",
            "--json",
        ]
    )
    data = json.loads(res.stdout or "{}")
    files = data.get("files", data if isinstance(data, list) else [])
    if files:
        return files[0]["id"]
    created = run_gog(["drive", "mkdir", folder_name, "--json"])
    cdata = json.loads(created.stdout or "{}")
    folder_id = cdata.get("id") or (cdata.get("folder") or {}).get("id")
    if not folder_id:
        raise RuntimeError(f"Failed to create Drive folder {folder_name}: {created.stdout}")
    return folder_id


def upload_snapshot(folder_id: str, snapshot_path: Path) -> None:
    res = run_gog(
        [
            "drive",
            "ls",
            "--parent",
            folder_id,
            "--query",
            f"name='{SNAPSHOT_FILENAME}' and trashed=false",
            "--json",
        ]
    )
    data = json.loads(res.stdout or "{}")
    files = data.get("files", data if isinstance(data, list) else [])
    if files:
        file_id = files[0]["id"]
        run_gog(["drive", "upload", str(snapshot_path), "--replace", file_id])
    else:
        run_gog(["drive", "upload", str(snapshot_path), "--parent", folder_id])


def write_manifest(state_dir: Path, payload: dict[str, object]) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = state_dir / MANIFEST_FILENAME
    tmp_path = state_dir / f".{MANIFEST_FILENAME}.tmp"
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(manifest_path)
    return manifest_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Mirror skills-mutable Markdown snapshot to Drive")
    parser.add_argument("--repo", default="skills-mutable", choices=["skills-mutable"])
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--state-dir", type=Path, default=STATE_DIR)
    parser.add_argument("--now", action="store_true", help="Run immediately")
    parser.add_argument("--dry-run", action="store_true", help="Render & scan only; skip Drive upload")
    args = parser.parse_args()

    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    files = collect_text_files(args.source)
    if not files:
        print(f"[skills-mutable-drive-sync] No eligible files under {args.source}; exiting cleanly.")
        if not args.dry_run:
            write_manifest(
                args.state_dir,
                {
                    "repo": args.repo,
                    "status": "empty",
                    "file_count": 0,
                    "created_at": now_iso,
                    "drive_folder": DRIVE_FOLDER,
                    "filename": SNAPSHOT_FILENAME,
                },
            )
        return 0

    markdown = render_snapshot(args.source, files, now_iso)
    hits = scan_for_secrets(markdown)
    if hits:
        print(
            f"FAIL-CLOSED SECRET SCAN: blocked upload of {SNAPSHOT_FILENAME}; matched rules: {', '.join(hits)}",
            file=sys.stderr,
        )
        return 2

    if args.dry_run:
        print(
            f"[dry-run] OK: rendered {len(files)} files ({len(markdown)} bytes), 0 secret hits."
        )
        return 0

    with tempfile.TemporaryDirectory(prefix="skills-mutable-sync-") as tmpdir:
        snap_path = Path(tmpdir) / SNAPSHOT_FILENAME
        snap_path.write_text(markdown, encoding="utf-8")
        folder_id = ensure_drive_folder(DRIVE_FOLDER)
        upload_snapshot(folder_id, snap_path)

    manifest_path = write_manifest(
        args.state_dir,
        {
            "repo": args.repo,
            "status": "ok",
            "file_count": len(files),
            "bytes": len(markdown.encode("utf-8")),
            "created_at": now_iso,
            "drive_folder": DRIVE_FOLDER,
            "filename": SNAPSHOT_FILENAME,
        },
    )
    print(
        f"[skills-mutable-drive-sync] Uploaded {len(files)} files to Drive/{DRIVE_FOLDER}/{SNAPSHOT_FILENAME}; manifest={manifest_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
