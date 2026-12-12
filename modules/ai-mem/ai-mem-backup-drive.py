#!/usr/bin/env python3
"""6-hourly age-encrypted Supermemory PGlite backup to Google Drive."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any

from ai_mem_common import (
    FOLDER_MIME_TYPE,
    STATE_DIR,
    build_gog_env,
    gog_drive_ls_all,
    run_gog,
    utc_now,
    utc_now_iso,
    write_json_atomic,
)

DATA_DIR = Path("/mnt/ssd/supermemory/data")
BACKUP_FILES = ("data", "embedding-plan.json", "instance-id")
DRIVE_ROOT_NAME = "supermemory-backups"
LATEST_META_NAME = "_LATEST.json"
LOCK_PATH = STATE_DIR / "mem-backup.lock"
MANIFEST_PATH = STATE_DIR / "mem-backup-manifest.json"
LOG_PATH = STATE_DIR / "mem-backup.log"
MIN_DATA_BYTES = 1_048_576
KEEP_COUNT = 14
AGE_BIN = "/usr/bin/age"
AGE_KEY_RE = re.compile(r"\bage1[0-9a-z]{50,}\b")
ARCHIVE_RE = re.compile(r"^supermemory-data-(\d{8}T\d{6}Z)\.tar\.gz(?:\.age)?$")
RETRY_BACKOFFS = (5, 15)


def acquire_backup_lock(lock_path: Path = LOCK_PATH) -> int | None:
    """Acquire non-blocking exclusive flock on mem-backup.lock; never unlink."""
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


def release_backup_lock(fd: int) -> None:
    """Unlock and close the persistent flock fd without unlinking the file."""
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def extract_drive_id(payload: Any) -> str:
    """Extract a non-empty Drive file or folder ID from gog JSON output."""
    if isinstance(payload, dict):
        raw = payload.get("id")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        for key in ("file", "folder", "result", "data"):
            nested = payload.get(key)
            if isinstance(nested, dict):
                nraw = nested.get("id")
                if isinstance(nraw, str) and nraw.strip():
                    return nraw.strip()
    raise RuntimeError(f"Missing Drive ID in gog JSON response: {payload!r}")


def read_live_snapshot_buffers() -> tuple[dict[str, bytes], str, int, int]:
    """Read D1 files atomically from disk; assert SMD1 magic and >= 1 MiB size."""
    if not os.path.ismount("/mnt/ssd"):
        raise RuntimeError("/mnt/ssd is not mounted")

    data_path = DATA_DIR / "data"
    raw_fd = os.open(data_path, os.O_RDONLY)
    fd: int | None = raw_fd
    try:
        st = os.fstat(raw_fd)
        data_mtime = int(st.st_mtime)
        fh = os.fdopen(raw_fd, "rb")
        fd = None
        with fh:
            data_bytes = fh.read()
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)

    if len(data_bytes) < MIN_DATA_BYTES:
        raise RuntimeError(
            f"{data_path} is undersized ({len(data_bytes)} bytes < {MIN_DATA_BYTES})"
        )
    if data_bytes[:4] != b"SMD1":
        raise RuntimeError(f"{data_path} missing SMD1 magic header")

    data_sha256 = hashlib.sha256(data_bytes).hexdigest()

    buffers: dict[str, bytes] = {"data": data_bytes}
    for name in ("embedding-plan.json", "instance-id"):
        p = DATA_DIR / name
        if not p.is_file():
            raise RuntimeError(f"Required Supermemory file missing: {p}")
        buffers[name] = p.read_bytes()

    return buffers, data_sha256, len(data_bytes), data_mtime


def build_tar_gz(
    buffers: dict[str, bytes],
    archive_path: Path,
    now_epoch: int,
) -> tuple[str, int]:
    """Bundle D1 buffers into gzip-1 tar.gz and return (sha256_hex, size_bytes)."""
    modes = {
        "data": 0o600,
        "embedding-plan.json": 0o600,
        "instance-id": 0o644,
    }
    with tarfile.open(archive_path, "w:gz", compresslevel=1) as tf:
        for name in BACKUP_FILES:
            payload = buffers[name]
            info = tarfile.TarInfo(name=name)
            info.size = len(payload)
            info.mode = modes[name]
            info.mtime = now_epoch
            tf.addfile(info, io.BytesIO(payload))

    archive_bytes = archive_path.read_bytes()
    archive_sha256 = hashlib.sha256(archive_bytes).hexdigest()
    return archive_sha256, len(archive_bytes)


def load_age_recipients() -> list[str]:
    """Load unique public age1 recipients from env or .sops.yaml (fail-closed)."""
    raw_env = os.environ.get("SUPERMEMORY_BACKUP_AGE_RECIPIENTS", "").strip()
    if raw_env:
        keys = sorted(set(AGE_KEY_RE.findall(raw_env)))
        if keys:
            return keys
        raise RuntimeError("SUPERMEMORY_BACKUP_AGE_RECIPIENTS contains no valid age1 public keys")

    sops_yaml = os.environ.get("SUPERMEMORY_BACKUP_SOPS_YAML", "").strip()
    if not sops_yaml:
        raise RuntimeError(
            "Missing SUPERMEMORY_BACKUP_SOPS_YAML or SUPERMEMORY_BACKUP_AGE_RECIPIENTS"
        )
    sops_path = Path(sops_yaml)
    if not sops_path.is_file():
        raise RuntimeError(f"SOPS recipient file not found: {sops_path}")
    keys = sorted(set(AGE_KEY_RE.findall(sops_path.read_text(encoding="utf-8"))))
    if not keys:
        raise RuntimeError(f"No valid age1 public keys found in {sops_path}")
    return keys


def resolve_age_bin(age_bin: str | None = None) -> str:
    """Resolve the age binary from explicit override, env, Nix-patched AGE_BIN, or PATH."""
    if age_bin:
        return age_bin
    env_bin = os.environ.get("AGE_BIN", "").strip()
    if env_bin:
        return env_bin
    if os.path.exists(AGE_BIN):
        return AGE_BIN
    return shutil.which("age") or AGE_BIN


def encrypt_archive_age(
    src_tar_gz: Path,
    dst_age: Path,
    recipients: list[str],
    age_bin: str | None = None,
) -> tuple[str, int]:
    """Encrypt tar.gz archive with age public recipients and return (sha256_hex, size_bytes)."""
    if not recipients:
        raise RuntimeError("At least one age recipient is required")
    cmd = [resolve_age_bin(age_bin), "-e"]
    for recipient in recipients:
        cmd.extend(["-r", recipient])
    cmd.extend(["-o", str(dst_age), str(src_tar_gz)])
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)  # noqa: S603
    if proc.returncode != 0:
        raise RuntimeError(
            f"age encryption failed (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    enc_bytes = dst_age.read_bytes()
    if not enc_bytes.startswith(b"age-encryption.org/v1\n"):
        raise RuntimeError("Encrypted backup missing age-encryption.org/v1 header")
    return hashlib.sha256(enc_bytes).hexdigest(), len(enc_bytes)


def find_or_create_backup_folder(env: dict[str, str]) -> str:
    """Find or create top-level Drive folder supermemory-backups/."""
    entries = gog_drive_ls_all(
        query=f'name = "{DRIVE_ROOT_NAME}" and "root" in parents and trashed = false',
        extra_args=["--no-all-drives"],
        env=env,
        max_per_page=20,
    )
    matches = [
        e
        for e in entries
        if e.get("mimeType") == FOLDER_MIME_TYPE
        and e.get("name") == DRIVE_ROOT_NAME
        and not e.get("trashed", False)
        and isinstance(e.get("id"), str)
        and e["id"].strip()
    ]
    if matches:
        return str(matches[0]["id"]).strip()

    resp = run_gog(
        ["drive", "mkdir", DRIVE_ROOT_NAME, "--json", "--results-only"],
        env=env,
        parse_json=True,
    )
    return extract_drive_id(resp)


def upload_archive_with_retry(
    archive_path: Path,
    folder_id: str,
    snapshot_name: str,
    env: dict[str, str],
) -> str:
    """Upload archive to Drive with up to 3 attempts (5s/15s backoff)."""
    args = [
        "drive",
        "upload",
        str(archive_path),
        "--parent",
        folder_id,
        "--name",
        snapshot_name,
        "--mime-type",
        "application/octet-stream",
        "--json",
        "--results-only",
    ]
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            resp = run_gog(args, env=env, parse_json=True, timeout=300)
            file_id = extract_drive_id(resp)
            if not file_id:
                raise RuntimeError("Empty Drive file ID returned")
            return file_id
        except Exception as exc:
            last_exc = exc
            if attempt < len(RETRY_BACKOFFS):
                time.sleep(RETRY_BACKOFFS[attempt])
    raise RuntimeError(f"Drive upload failed after 3 attempts: {last_exc}")


def upload_latest_metadata(
    manifest: dict[str, Any],
    folder_id: str,
    folder_entries: list[dict[str, Any]],
    env: dict[str, str],
    tmp_dir: Path,
) -> None:
    """Upload or replace _LATEST.json inside supermemory-backups/."""
    existing = [
        e
        for e in folder_entries
        if e.get("mimeType") != FOLDER_MIME_TYPE
        and e.get("name") == LATEST_META_NAME
        and not e.get("trashed", False)
        and isinstance(e.get("id"), str)
        and e["id"].strip()
    ]
    latest_path = tmp_dir / LATEST_META_NAME
    write_json_atomic(latest_path, manifest)

    args = ["drive", "upload", str(latest_path)]
    if existing:
        args.extend(["--replace", str(existing[0]["id"]).strip()])
    else:
        args.extend(["--parent", folder_id])
    args.extend(
        [
            "--name",
            LATEST_META_NAME,
            "--mime-type",
            "application/json",
            "--json",
            "--results-only",
        ]
    )
    run_gog(args, env=env, parse_json=True, timeout=120)


def prune_old_snapshots(
    folder_entries: list[dict[str, Any]],
    keep: int,
    preserve_id: str,
    env: dict[str, str],
) -> int:
    """Delete matching snapshots beyond newest `keep`, always preserving preserve_id."""
    matched: list[tuple[str, str, str]] = []
    for entry in folder_entries:
        if entry.get("trashed", False) or entry.get("mimeType") == FOLDER_MIME_TYPE:
            continue
        name = str(entry.get("name") or "")
        file_id = str(entry.get("id") or "").strip()
        m = ARCHIVE_RE.match(name)
        if m and file_id:
            matched.append((m.group(1), name, file_id))

    matched.sort(key=lambda item: item[0], reverse=True)
    keep_ids = {item[2] for item in matched[:keep]}
    keep_ids.add(preserve_id)

    pruned = 0
    for _, name, file_id in matched:
        if file_id in keep_ids:
            continue
        try:
            run_gog(
                ["drive", "delete", file_id, "--force"],
                env=env,
                parse_json=False,
                timeout=60,
            )
            pruned += 1
        except Exception as exc:
            print(
                f"{utc_now_iso()} WARN prune failed name={name} id={file_id}: {exc}",
                file=sys.stderr,
                flush=True,
            )
    return pruned


def append_log_line(line: str) -> None:
    """Append a single status line to mem-backup.log."""
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="6-hourly age-encrypted Supermemory PGlite backup to Google Drive."
    )
    parser.add_argument(
        "--now",
        action="store_true",
        help="Execute live backup to Google Drive.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Create and verify age-encrypted .tar.gz.age backup locally without mutating Drive or manifest.",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=KEEP_COUNT,
        help=f"Number of newest Drive snapshots to retain (default: {KEEP_COUNT}).",
    )
    args = parser.parse_args()

    if not args.now and not args.dry_run:
        parser.error("Specify --now or --dry-run")
    if args.keep < 1:
        parser.error("--keep must be >= 1")

    lock_fd = acquire_backup_lock()
    if lock_fd is None:
        print("mem-backup skipped: lock held", flush=True)
        return 0

    try:
        now_dt = utc_now()
        created_at = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        stamp = now_dt.strftime("%Y%m%dT%H%M%SZ")
        plain_name = f"supermemory-data-{stamp}.tar.gz"
        snapshot_name = f"{plain_name}.age"

        recipients = load_age_recipients()
        buffers, data_sha256, data_size, data_mtime = read_live_snapshot_buffers()

        with tempfile.TemporaryDirectory(prefix="sm-backup-") as tmp:
            tmp_dir = Path(tmp)
            plain_path = tmp_dir / plain_name
            archive_path = tmp_dir / snapshot_name
            build_tar_gz(buffers, plain_path, int(now_dt.timestamp()))
            archive_sha256, archive_size = encrypt_archive_age(
                plain_path, archive_path, recipients
            )
            plain_path.unlink(missing_ok=True)

            if args.dry_run:
                print(
                    f"[dry-run] snapshot={snapshot_name} encrypted=age "
                    f"recipients={len(recipients)} "
                    f"data_size={data_size} data_sha256={data_sha256[:12]} "
                    f"archive_size={archive_size} archive_sha256={archive_sha256[:12]} "
                    f"target_folder={DRIVE_ROOT_NAME}/ keep={args.keep}",
                    flush=True,
                )
                return 0

            env = build_gog_env()
            folder_id = find_or_create_backup_folder(env)
            drive_file_id = upload_archive_with_retry(
                archive_path, folder_id, snapshot_name, env
            )

            manifest: dict[str, Any] = {
                "schema_version": 2,
                "encrypted": True,
                "encryption": "age",
                "age_recipients_count": len(recipients),
                "snapshot_name": snapshot_name,
                "drive_folder_id": folder_id,
                "drive_file_id": drive_file_id,
                "created_at": created_at,
                "archive_sha256": archive_sha256,
                "archive_size": archive_size,
                "data_sha256": data_sha256,
                "data_size": data_size,
                "data_mtime": data_mtime,
                "files": list(BACKUP_FILES),
            }

            folder_entries = gog_drive_ls_all(
                parent_id=folder_id, env=env, max_per_page=100
            )
            upload_latest_metadata(manifest, folder_id, folder_entries, env, tmp_dir)
            write_json_atomic(MANIFEST_PATH, manifest)

            pruned = prune_old_snapshots(folder_entries, args.keep, drive_file_id, env)
            log_line = (
                f"{created_at} OK snapshot={snapshot_name} "
                f"drive_file_id={drive_file_id} archive_size={archive_size} "
                f"data_size={data_size} pruned={pruned}"
            )
            append_log_line(log_line)
            print(log_line, flush=True)
            return 0
    finally:
        release_backup_lock(lock_fd)


if __name__ == "__main__":
    raise SystemExit(main())
