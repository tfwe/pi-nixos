#!/usr/bin/env python3
"""Mirror repos as readable Markdown snapshots to Google Drive.

Supported repos:
- skills-mutable: /var/lib/hermes/skills-mutable -> Drive/hermes-skills-mutable/skills-mutable-snapshot.md
- pi-nixos: shallow checkout of tfwe/pi-nixos -> Drive/pi-nixos-mirror/{pi-nixos-snapshot.md, GITHUB_STATE.md}

Invariants:
- Never targets AI-Memory, never uses rclone, never uploads tarballs or .git/
- Excludes secrets/ and .git/
- Fail-closed secret regex scan before any upload
- Writes freshness manifest to ~/.local/ai-memory/.state/
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

try:
    import ai_mem_common

    GOG_BIN = getattr(ai_mem_common, "GOG_BIN", shutil.which("gog") or "gog")
    STATE_DIR = Path(
        getattr(ai_mem_common, "STATE_DIR", Path.home() / ".local/ai-memory/.state")
    )
    _BUILD_GOG_ENV = getattr(ai_mem_common, "build_gog_env", None)
    _WRITE_JSON_ATOMIC = getattr(ai_mem_common, "write_json_atomic", None)
except Exception:
    GOG_BIN = os.environ.get("GOG_BIN") or shutil.which("gog") or "gog"
    STATE_DIR = Path.home() / ".local/ai-memory/.state"
    _BUILD_GOG_ENV = None
    _WRITE_JSON_ATOMIC = None

DEFAULT_SOURCE = Path("/var/lib/hermes/skills-mutable")
DEFAULT_PI_NIXOS_CACHE = Path.home() / ".local/ai-memory/.cache/pi-nixos"
PI_NIXOS_REPO = "tfwe/pi-nixos"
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
    ".env",
}

SECRET_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("github_classic_pat", re.compile(r"ghp_[A-Za-z0-9]{20,}")),
    ("github_fine_pat", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("openai_or_api_sk", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("age_secret_key", re.compile(r"AGE-" r"SECRET-KEY-[A-Z0-9]{20,}")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*" r"PRIVATE KEY-----")),
    ("sops_metadata", re.compile(r"^\s*sops:\s*$", re.MULTILINE)),
    ("bearer_token", re.compile(r"Bearer\s+[A-Za-z0-9._-]{20,}")),
    ("telegram_bot_token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("google_oauth_client_secret", re.compile(r"\bGOCSPX-[0-9A-Za-z_-]{20,}\b")),
    ("google_oauth_access_token", re.compile(r"\bya29\.[0-9A-Za-z_-]{20,}\b")),
    ("tailscale_key", re.compile(r"\btskey-" r"(?:auth|api|client)-[A-Za-z0-9_-]{10,}\b")),
]


def is_excluded(rel_path: Path) -> bool:
    for part in rel_path.parts:
        if part in EXCLUDED_DIRS:
            return True
    name = rel_path.name
    if name == ".env" or name.startswith(".env."):
        return True
    if any(s.lower() == ".env" for s in rel_path.suffixes):
        return True
    return rel_path.suffix.lower() in EXCLUDED_SUFFIXES


def _on_walk_error(err: OSError) -> None:
    if isinstance(err, PermissionError):
        raise err


def collect_text_files(source_dir: Path) -> list[tuple[Path, str]]:
    try:
        st = os.stat(source_dir)
    except FileNotFoundError:
        return []
    if not stat.S_ISDIR(st.st_mode):
        return []
    # Fail loudly if the root directory itself is unreadable (e.g. 0700 owned by another user).
    os.listdir(source_dir)

    collected: list[tuple[Path, str]] = []
    for root, dirnames, filenames in os.walk(source_dir, onerror=_on_walk_error):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS)
        root_path = Path(root)
        for name in sorted(filenames):
            path = root_path / name
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(source_dir)
            if is_excluded(rel):
                continue
            try:
                if path.stat().st_size > MAX_FILE_BYTES:
                    continue
                raw = path.read_bytes()
            except PermissionError:
                raise
            except OSError:
                continue
            if b"\x00" in raw:
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            collected.append((rel, text))
    collected.sort(key=lambda item: item[0])
    return collected


def git_head_sha(source_dir: Path) -> str:
    if not (source_dir / ".git").exists():
        return "none"
    try:
        res = subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
            ["git", "-C", str(source_dir), "rev-parse", "--short", "HEAD"],  # noqa: S607  # fixed system binary resolved on PATH
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return res.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def render_snapshot(
    source_dir: Path,
    files: list[tuple[Path, str]],
    now_iso: str,
    title: str = "Hermes `skills-mutable` Snapshot",
) -> str:
    head = git_head_sha(source_dir)
    lines = [
        f"# {title}",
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
    env = _BUILD_GOG_ENV() if callable(_BUILD_GOG_ENV) else os.environ.copy()
    return subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
        [GOG_BIN, *args, "--no-input"],
        check=True,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )


@contextlib.contextmanager
def repo_sync_lock(lock_path: Path) -> Iterator[bool]:
    """Acquire non-blocking exclusive flock on lock_path; never unlink lockfile."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    acquired = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def _fallback_write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def ensure_drive_folder(folder_name: str) -> str:
    res = run_gog(
        [
            "drive",
            "ls",
            "--query",
            f"name='{folder_name}' and 'root' in parents and mimeType='application/vnd.google-apps.folder' and trashed=false",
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


def upload_snapshot(
    folder_id: str, snapshot_path: Path, filename: str = SNAPSHOT_FILENAME
) -> None:
    res = run_gog(
        [
            "drive",
            "ls",
            "--parent",
            folder_id,
            "--query",
            f"name='{filename}' and trashed=false",
            "--json",
        ]
    )
    data = json.loads(res.stdout or "{}")
    files = data.get("files", data if isinstance(data, list) else [])
    if files:
        file_id = files[0]["id"]
        run_gog(["drive", "upload", str(snapshot_path), "--replace", file_id, "--name", filename])
    else:
        run_gog(["drive", "upload", str(snapshot_path), "--parent", folder_id, "--name", filename])


def write_manifest(
    state_dir: Path, payload: dict[str, object], manifest_filename: str = MANIFEST_FILENAME
) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = state_dir / manifest_filename
    if callable(_WRITE_JSON_ATOMIC):
        _WRITE_JSON_ATOMIC(manifest_path, payload)
    else:
        _fallback_write_json_atomic(manifest_path, payload)
    return manifest_path


def _git_auth_env(token: str) -> dict[str, str]:
    env = os.environ.copy()
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {basic}"
        env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def sync_pi_nixos_checkout(cache_dir: Path, token: str) -> None:
    repo_url = f"https://github.com/{PI_NIXOS_REPO}.git"
    env = _git_auth_env(token)
    if (cache_dir / ".git").exists():
        subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
            ["git", "-C", str(cache_dir), "fetch", "--depth", "1", "origin", "main"],  # noqa: S607  # fixed system binary resolved on PATH
            check=True,
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
        )
        subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
            ["git", "-C", str(cache_dir), "reset", "--hard", "FETCH_HEAD"],  # noqa: S607  # fixed system binary resolved on PATH
            check=True,
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
    else:
        cache_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
            [  # noqa: S607  # fixed system binary resolved on PATH
                "git",
                "clone",
                "--depth",
                "1",
                "--branch",
                "main",
                repo_url,
                str(cache_dir),
            ],
            check=True,
            capture_output=True,
            text=True,
            env=env,
            timeout=180,
        )


def github_api_get(path: str, token: str) -> object:
    url = f"https://api.github.com{path}"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "pi-nixos-drive-sync",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310  # internal https URL, explicit timeout
        return json.loads(resp.read().decode("utf-8"))


def render_github_state(token: str, now_iso: str) -> str:
    repo_data = github_api_get(f"/repos/{PI_NIXOS_REPO}", token)
    milestones = github_api_get(f"/repos/{PI_NIXOS_REPO}/milestones?state=open", token)
    issues_raw = github_api_get(
        f"/repos/{PI_NIXOS_REPO}/issues?state=open&per_page=100", token
    )
    pulls = github_api_get(
        f"/repos/{PI_NIXOS_REPO}/pulls?state=all&sort=updated&direction=desc&per_page=20",
        token,
    )
    branches = github_api_get(f"/repos/{PI_NIXOS_REPO}/branches?per_page=30", token)
    runs_data = github_api_get(
        f"/repos/{PI_NIXOS_REPO}/actions/runs?per_page=15", token
    )

    issues = [
        i for i in (issues_raw if isinstance(issues_raw, list) else []) if "pull_request" not in i
    ]
    runs = (runs_data or {}).get("workflow_runs", []) if isinstance(runs_data, dict) else []

    lines = [
        f"# `{PI_NIXOS_REPO}` GitHub State",
        "",
        f"- **Generated (UTC):** `{now_iso}`",
        f"- **Default branch:** `{repo_data.get('default_branch', 'main')}`"
        if isinstance(repo_data, dict)
        else "- **Default branch:** `main`",
        f"- **Visibility:** `{'private' if isinstance(repo_data, dict) and repo_data.get('private') else 'public'}`",
        "",
        "## Open Milestones",
        "",
    ]
    if isinstance(milestones, list) and milestones:
        for m in milestones:
            lines.append(
                f"- **{m.get('title')}** (open: {m.get('open_issues', 0)}, closed: {m.get('closed_issues', 0)}) — {m.get('description') or ''}"
            )
    else:
        lines.append("_None_")

    lines.extend(["", "## Open Issues", ""])
    if issues:
        for iss in issues:
            ms = (iss.get("milestone") or {}).get("title") or "no-milestone"
            labels = ", ".join(lb.get("name", "") for lb in (iss.get("labels") or []))
            lbl_str = f" [{labels}]" if labels else ""
            lines.append(f"- **#{iss.get('number')}** ({ms}){lbl_str}: {iss.get('title')}")
    else:
        lines.append("_None_")

    lines.extend(["", "## Recent Pull Requests", ""])
    if isinstance(pulls, list) and pulls:
        for pr in pulls:
            lines.append(
                f"- **#{pr.get('number')}** [{pr.get('state')}] {pr.get('title')} (`{pr.get('head', {}).get('ref', '')}`)"
            )
    else:
        lines.append("_None_")

    lines.extend(["", "## Branches", ""])
    if isinstance(branches, list) and branches:
        for br in branches:
            sha = (br.get("commit") or {}).get("sha", "")[:7]
            lines.append(f"- `{br.get('name')}` (`{sha}`)")
    else:
        lines.append("_None_")

    lines.extend(["", "## Recent CI Runs", ""])
    if runs:
        for r in runs:
            lines.append(
                f"- `{r.get('name')}` #{r.get('run_number')} — **{r.get('conclusion') or r.get('status')}** (`{r.get('head_branch')}` @ `{str(r.get('head_sha', ''))[:7]}`)"
            )
    else:
        lines.append("_None_")

    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Mirror repo Markdown snapshot to Drive")
    parser.add_argument(
        "--repo", default="skills-mutable", choices=["skills-mutable", "pi-nixos"]
    )
    parser.add_argument("--source", type=Path, default=None)
    parser.add_argument("--state-dir", type=Path, default=STATE_DIR)
    parser.add_argument("--now", action="store_true", help="Run immediately")
    parser.add_argument("--dry-run", action="store_true", help="Render & scan only; skip Drive upload")
    args = parser.parse_args()

    if args.dry_run:
        return _run_sync(args)

    lock_path = args.state_dir / f"repo-sync-{args.repo}.lock"
    with repo_sync_lock(lock_path) as acquired:
        if not acquired:
            print(f"[{args.repo}-drive-sync] skipped: {lock_path.name} held", flush=True)
            return 0
        return _run_sync(args)


def _run_sync(args: argparse.Namespace) -> int:
    now_iso = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    if args.repo == "pi-nixos":
        token = os.environ.get("GITHUB_TOKEN", "").strip()
        if not token and not args.dry_run:
            print("ERROR: GITHUB_TOKEN is required for --repo pi-nixos", file=sys.stderr)
            return 1
        source_dir = args.source or DEFAULT_PI_NIXOS_CACHE
        if token and not (args.source and (args.source / ".git").exists() and args.dry_run):
            sync_pi_nixos_checkout(source_dir, token)
        try:
            files = collect_text_files(source_dir)
        except PermissionError as exc:
            print(f"ERROR: Permission denied reading {source_dir}: {exc}", file=sys.stderr)
            return 1
        if not files:
            print(f"[pi-nixos-drive-sync] No eligible files under {source_dir}", file=sys.stderr)
            return 1

        snapshot_md = render_snapshot(
            source_dir, files, now_iso, title="`tfwe/pi-nixos` Repository Snapshot"
        )
        hits = scan_for_secrets(snapshot_md)
        if hits:
            print(
                f"FAIL-CLOSED SECRET SCAN: blocked upload of pi-nixos-snapshot.md; matched rules: {', '.join(hits)}",
                file=sys.stderr,
            )
            return 2

        github_state_md = render_github_state(token, now_iso) if token else "# `tfwe/pi-nixos` GitHub State\n\n_Dry-run without GITHUB_TOKEN_\n"
        state_hits = scan_for_secrets(github_state_md)
        if state_hits:
            print(
                f"FAIL-CLOSED SECRET SCAN: blocked upload of GITHUB_STATE.md; matched rules: {', '.join(state_hits)}",
                file=sys.stderr,
            )
            return 2

        if args.dry_run:
            print(
                f"[dry-run] OK: rendered {len(files)} files ({len(snapshot_md)} bytes) + GITHUB_STATE.md ({len(github_state_md)} bytes), 0 secret hits."
            )
            return 0

        drive_folder = "pi-nixos-mirror"
        snapshot_name = "pi-nixos-snapshot.md"
        state_name = "GITHUB_STATE.md"
        manifest_name = "pi-nixos-mirror-manifest.json"
        with tempfile.TemporaryDirectory(prefix="pi-nixos-sync-") as tmpdir:
            snap_path = Path(tmpdir) / snapshot_name
            snap_path.write_text(snapshot_md, encoding="utf-8")
            state_path = Path(tmpdir) / state_name
            state_path.write_text(github_state_md, encoding="utf-8")
            folder_id = ensure_drive_folder(drive_folder)
            upload_snapshot(folder_id, snap_path, filename=snapshot_name)
            upload_snapshot(folder_id, state_path, filename=state_name)

        manifest_path = write_manifest(
            args.state_dir,
            {
                "repo": args.repo,
                "status": "ok",
                "file_count": len(files),
                "bytes": len(snapshot_md.encode("utf-8")),
                "github_state_bytes": len(github_state_md.encode("utf-8")),
                "created_at": now_iso,
                "drive_folder": drive_folder,
                "files": [snapshot_name, state_name],
            },
            manifest_filename=manifest_name,
        )
        print(
            f"[pi-nixos-drive-sync] Uploaded {len(files)} files + {state_name} to Drive/{drive_folder}/; manifest={manifest_path}"
        )
        return 0

    source_dir = args.source or DEFAULT_SOURCE
    try:
        files = collect_text_files(source_dir)
    except PermissionError as exc:
        print(f"ERROR: Permission denied reading {source_dir}: {exc}", file=sys.stderr)
        return 1
    if not files:
        print(f"[skills-mutable-drive-sync] No eligible files under {source_dir}; exiting cleanly.")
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

    markdown = render_snapshot(source_dir, files, now_iso)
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
