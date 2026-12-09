#!/usr/bin/env python3
"""Phase 3 Drive inbox -> Supermemory + Drive processed/YYYY-MM ingest script."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from ai_mem_common import (
    FOLDER_MIME_TYPE,
    INGESTED_DB_PATH,
    PDFTOTEXT_BIN,
    PROCESSED_DIR,
    SHORTCUT_MIME_TYPE,
    build_gog_env,
    extract_ls_entries,
    gog_drive_ls_all,
    load_client_env,
    parse_rfc3339_utc,
    run_gog,
    sync_lock,
    utc_now,
    utc_now_iso,
    verify_drive_folders,
)

INGESTED_TABLE_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS ingested ("
    "drive_file_id TEXT PRIMARY KEY, "
    "file_name TEXT NOT NULL, "
    "mime_type TEXT, "
    "modified_time TEXT, "
    "sha256 TEXT, "
    "supermemory_doc_id TEXT, "
    "ingested_at TEXT NOT NULL);"
)

GOOGLE_EXPORT_MIMES: dict[str, tuple[str, list[str]]] = {
    "application/vnd.google-apps.document": (".md", ["--format", "md"]),
    "application/vnd.google-apps.spreadsheet": (".csv", ["--format", "csv"]),
    "application/vnd.google-apps.presentation": (".txt", ["--format", "txt"]),
}

TEXT_MIME_EXTS: dict[str, str] = {
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/x-markdown": ".md",
    "text/csv": ".csv",
    "application/csv": ".csv",
    "application/json": ".json",
    "text/json": ".json",
    "application/xml": ".xml",
    "text/xml": ".xml",
    "application/yaml": ".yaml",
    "application/x-yaml": ".yaml",
    "text/yaml": ".yaml",
    "text/x-yaml": ".yaml",
}

ALLOWED_TEXT_EXTS = {".txt", ".md", ".markdown", ".csv", ".json", ".xml", ".yaml", ".yml"}
MAX_DOC_BYTES = 2400


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(description="Ingest Drive inbox files into Supermemory.")
    parser.add_argument(
        "--now",
        action="store_true",
        help="Run an immediate ingest cycle.",
    )
    parser.add_argument(
        "--no-publish",
        action="store_true",
        help="Do not trigger ai-mem-publish after ingesting files.",
    )
    return parser.parse_args()


def sanitize_log_name(name: str) -> str:
    """Sanitize filename for single-line structured logging."""
    return name.replace('"', '\\"').replace("\n", " ").replace("\r", " ")


def sanitize_stem(stem: str) -> str:
    """Produce a filesystem-safe stem for local processed archive filenames."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._")
    return cleaned or "file"


def log_file_event(
    *,
    file_id: str,
    name: str,
    mime: str,
    action: str,
    reason: str,
    sha256_hex: str = "-",
    sm_doc_id: str = "-",
    month: str = "-",
) -> None:
    """Emit one UTC log line per file per plan section 2.8."""
    sha_short = sha256_hex[:12] if sha256_hex and sha256_hex != "-" else "-"
    print(
        f'{utc_now_iso()} ingest file_id={file_id} name="{sanitize_log_name(name)}" '
        f"mime={mime or '-'} action={action} reason={reason} "
        f"sha256={sha_short} sm_doc_id={sm_doc_id or '-'} month={month}",
        flush=True,
    )


def resolve_download_spec(mime_type: str, file_name: str) -> tuple[str, list[str], str] | None:
    """Return (ext, gog_download_extra_args, kind) or None if unsupported."""
    if mime_type in GOOGLE_EXPORT_MIMES:
        ext, flags = GOOGLE_EXPORT_MIMES[mime_type]
        return ext, flags, "google_export"
    if mime_type == "application/pdf":
        return ".pdf", [], "pdf"
    if mime_type in TEXT_MIME_EXTS:
        orig_ext = Path(file_name).suffix.lower()
        ext = orig_ext if orig_ext in ALLOWED_TEXT_EXTS else TEXT_MIME_EXTS[mime_type]
        return ext, [], "text"
    return None


def download_and_extract(
    *,
    drive_file_id: str,
    file_name: str,
    mime_type: str,
    modified_time: str,
    ext: str,
    extra_flags: list[str],
    kind: str,
    tmp_path: Path,
    gog_env: dict[str, str],
) -> tuple[str, str]:
    """Download Drive file to tmp_path and return (utf8_text, sha256_hex)."""
    cmd = ["drive", "download", drive_file_id, *extra_flags, "--out", str(tmp_path), "--overwrite"]
    run_gog(cmd, env=gog_env, parse_json=False)

    raw_bytes = tmp_path.read_bytes()
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()

    if kind == "pdf":
        proc = subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
            [PDFTOTEXT_BIN, "-layout", str(tmp_path), "-"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            stderr = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"pdftotext failed (exit {proc.returncode}): {stderr}")
        text = proc.stdout.decode("utf-8", errors="replace")
        if not text.strip():
            print(
                f"{utc_now_iso()} WARN empty/scanned PDF for file_id={drive_file_id}; emitting metadata stub",
                flush=True,
            )
            text = (
                "[PDF metadata stub: no extractable text]\n"
                f"File: {file_name}\n"
                f"Drive ID: {drive_file_id}\n"
                f"MIME: {mime_type}\n"
                f"Modified: {modified_time}\n"
                f"SHA-256: {sha256_hex}\n"
            )
        return text, sha256_hex

    return raw_bytes.decode("utf-8", errors="replace"), sha256_hex


def split_content_chunks(
    content: str,
    file_name: str,
    max_bytes: int = MAX_DOC_BYTES,
) -> list[str]:
    """Split oversized text into UTF-8 chunks <= max_bytes on paragraph/line boundaries."""
    if len(content.encode("utf-8")) <= max_bytes:
        return [content]

    prefix_reserve = len(f"[Part 99/99 of {file_name}]\n\n".encode())
    body_budget = max(400, max_bytes - prefix_reserve)

    def _hard_split(block: str) -> list[str]:
        parts: list[str] = []
        buf = ""
        for ch in block:
            if len((buf + ch).encode("utf-8")) > body_budget and buf:
                parts.append(buf)
                buf = ch
            else:
                buf += ch
        if buf:
            parts.append(buf)
        return parts

    raw_blocks = [b for b in re.split(r"\n{2,}", content.strip()) if b.strip()]
    units: list[str] = []
    for block in raw_blocks:
        if len(block.encode("utf-8")) <= body_budget:
            units.append(block)
        else:
            line_buf = ""
            for line in block.splitlines():
                cand = f"{line_buf}\n{line}" if line_buf else line
                if len(cand.encode("utf-8")) <= body_budget:
                    line_buf = cand
                else:
                    if line_buf:
                        units.append(line_buf)
                    if len(line.encode("utf-8")) <= body_budget:
                        line_buf = line
                    else:
                        units.extend(_hard_split(line))
                        line_buf = ""
            if line_buf:
                units.append(line_buf)

    chunks: list[str] = []
    current = ""
    for unit in units:
        cand = f"{current}\n\n{unit}" if current else unit
        if len(cand.encode("utf-8")) <= body_budget:
            current = cand
        else:
            if current:
                chunks.append(current)
            current = unit
    if current:
        chunks.append(current)

    total = len(chunks)
    if total <= 1:
        return chunks or [content]
    return [f"[Part {idx}/{total} of {file_name}]\n\n{chunk}" for idx, chunk in enumerate(chunks, 1)]


def _post_supermemory_document(
    *,
    sm_cfg: dict[str, str],
    payload: dict[str, Any],
    fallback_id: str,
) -> str:
    """POST one document payload to Supermemory /v3/documents with 1 retry on 5xx/timeout."""
    url = f"{sm_cfg['SUPERMEMORY_BASE_URL']}/v3/documents"
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {sm_cfg['SUPERMEMORY_API_KEY']}",
        "Content-Type": "application/json",
    }

    last_err: Exception | None = None
    for attempt in range(2):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310  # internal https URL, explicit timeout
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310  # internal https URL, explicit timeout
                resp_data = json.loads(resp.read().decode("utf-8"))
            doc_id = resp_data.get("id") if isinstance(resp_data, dict) else None
            return str(doc_id) if doc_id else fallback_id
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
            last_err = RuntimeError(f"Supermemory HTTP {exc.code}: {err_body}")
            if 500 <= exc.code < 600 and attempt == 0:
                continue
            raise last_err from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_err = RuntimeError(f"Supermemory request failed: {exc}")
            if attempt == 0:
                continue
            raise last_err from exc

    raise last_err or RuntimeError("Supermemory push failed")


def push_to_supermemory(
    *,
    sm_cfg: dict[str, str],
    content: str,
    drive_file_id: str,
    file_name: str,
    mime_type: str,
    modified_time: str,
    processed_month: str,
    sha256_hex: str,
) -> str:
    """POST document (auto-chunked to <= MAX_DOC_BYTES) to Supermemory /v3/documents."""
    chunks = split_content_chunks(content, file_name)
    total_parts = len(chunks)
    doc_ids: list[str] = []

    for part_idx, chunk_text in enumerate(chunks, 1):
        custom_id = f"drive:{drive_file_id}" if total_parts == 1 else f"drive:{drive_file_id}:p{part_idx}"
        meta: dict[str, Any] = {
            "source": "google-drive",
            "drive_file_id": drive_file_id,
            "file_name": file_name,
            "mime_type": mime_type,
            "modified_time": modified_time,
            "processed_month": processed_month,
            "sha256": sha256_hex,
            "drive_url": f"https://drive.google.com/file/d/{drive_file_id}/view",
        }
        if total_parts > 1:
            meta["part_index"] = part_idx
            meta["part_total"] = total_parts
        payload = {
            "content": chunk_text,
            "customId": custom_id,
            "containerTag": sm_cfg["SUPERMEMORY_CONTAINER_TAG"],
            "metadata": meta,
        }
        doc_ids.append(
            _post_supermemory_document(
                sm_cfg=sm_cfg,
                payload=payload,
                fallback_id=custom_id,
            )
        )

    return ",".join(doc_ids)


def check_failed_supermemory_docs(sm_cfg: dict[str, str]) -> int:
    """Detect and log any Supermemory documents stuck in status='failed'."""
    url = f"{sm_cfg['SUPERMEMORY_BASE_URL']}/v3/documents/list"
    payload = {
        "containerTags": [sm_cfg["SUPERMEMORY_CONTAINER_TAG"]],
        "limit": 50,
        "page": 1,
        "includeContent": False,
    }
    headers = {
        "Authorization": f"Bearer {sm_cfg['SUPERMEMORY_API_KEY']}",
        "Content-Type": "application/json",
    }
    req = urllib.request.Request(  # noqa: S310  # internal https URL, explicit timeout
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310  # internal https URL, explicit timeout
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"{utc_now_iso()} WARN failed_doc_check error={exc}", flush=True)
        return 0

    docs = data.get("memories") or data.get("documents") or data.get("results") or []
    failed = [d for d in docs if isinstance(d, dict) and d.get("status") == "failed"]
    for doc in failed:
        doc_id = doc.get("id") or "-"
        custom_id = doc.get("customId") or "-"
        title = sanitize_log_name(str(doc.get("title") or "(untitled)"))
        print(
            f'{utc_now_iso()} WARN supermemory_failed_doc id={doc_id} custom_id={custom_id} title="{title}"',
            flush=True,
        )
    return len(failed)


def ensure_processed_month_folder(
    *,
    processed_parent_id: str,
    yyyy_mm: str,
    cache: dict[str, str],
    gog_env: dict[str, str],
) -> str:
    """Find or create AI-Memory/processed/<YYYY-MM> on Drive, cached per run."""
    if yyyy_mm in cache:
        return cache[yyyy_mm]

    ls_payload = run_gog(
        [
            "drive",
            "ls",
            "--parent",
            processed_parent_id,
            "--query",
            f'name = "{yyyy_mm}"',
            "--json",
            "--results-only",
        ],
        env=gog_env,
        parse_json=True,
    )
    for entry in extract_ls_entries(ls_payload):
        if (
            entry.get("mimeType") == FOLDER_MIME_TYPE
            and entry.get("name") == yyyy_mm
            and not entry.get("trashed", False)
            and isinstance(entry.get("id"), str)
            and entry["id"]
        ):
            cache[yyyy_mm] = entry["id"]
            return entry["id"]

    mkdir_payload = run_gog(
        [
            "drive",
            "mkdir",
            yyyy_mm,
            "--parent",
            processed_parent_id,
            "--json",
            "--results-only",
        ],
        env=gog_env,
        parse_json=True,
    )
    folder_id: str | None = None
    if isinstance(mkdir_payload, dict):
        if isinstance(mkdir_payload.get("id"), str) and mkdir_payload["id"]:
            folder_id = mkdir_payload["id"]
        else:
            for key in ("folder", "file", "result", "data"):
                nested = mkdir_payload.get(key)
                if isinstance(nested, dict) and isinstance(nested.get("id"), str) and nested["id"]:
                    folder_id = nested["id"]
                    break
    if not folder_id:
        raise RuntimeError(f"Unexpected gog drive mkdir JSON shape: {mkdir_payload!r}")
    cache[yyyy_mm] = folder_id
    return folder_id


def open_ingested_db() -> sqlite3.Connection:
    """Open ingested.db and ensure schema exists."""
    INGESTED_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(INGESTED_DB_PATH)
    conn.execute(INGESTED_TABLE_SCHEMA)
    conn.commit()
    return conn


def trigger_publish() -> int:
    """Trigger ai-mem-publish via systemd if loaded, else direct subprocess."""
    probe = subprocess.run(
        ["systemctl", "--user", "show", "-p", "LoadState", "--value", "ai-mem-publish.service"],  # noqa: S607  # fixed system binary resolved on PATH
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode == 0 and probe.stdout.strip() == "loaded":
        proc = subprocess.run(
            ["systemctl", "--user", "start", "--no-block", "ai-mem-publish.service"],  # noqa: S607  # fixed system binary resolved on PATH
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            print(
                f"{utc_now_iso()} ERROR failed to start ai-mem-publish.service: {proc.stderr.strip()}",
                flush=True,
            )
            return proc.returncode
        return 0

    publish_script = Path(__file__).resolve().parent / "ai-mem-publish.py"
    fallback_proc = subprocess.run(  # noqa: S603  # fixed binary, list args, shell=False
        [sys.executable, str(publish_script), "--now"],
        stdin=subprocess.DEVNULL,
        check=False,
    )
    return fallback_proc.returncode


def run_ingest() -> tuple[int, int]:
    """Execute one ingest cycle while holding sync.lock. Return (ingested_count, error_count)."""
    gog_env = build_gog_env()
    sm_cfg = load_client_env()
    folders = verify_drive_folders(gog_env)
    inbox_entries = gog_drive_ls_all(parent_id=folders["inbox"]["id"], env=gog_env)

    conn = open_ingested_db()
    month_folder_cache: dict[str, str] = {}
    ingested_count = 0
    skipped_count = 0
    error_count = 0

    try:
        for entry in inbox_entries:
            drive_file_id = str(entry.get("id") or "")
            file_name = str(entry.get("name") or "")
            mime_type = str(entry.get("mimeType") or "")
            modified_time = str(entry.get("modifiedTime") or "")
            now_utc = utc_now()
            yyyy_mm = now_utc.strftime("%Y-%m")

            if entry.get("trashed", False):
                log_file_event(
                    file_id=drive_file_id,
                    name=file_name,
                    mime=mime_type,
                    action="skipped",
                    reason="trashed",
                )
                skipped_count += 1
                continue

            if mime_type == FOLDER_MIME_TYPE:
                log_file_event(
                    file_id=drive_file_id,
                    name=file_name,
                    mime=mime_type,
                    action="skipped",
                    reason="folder",
                )
                skipped_count += 1
                continue

            if mime_type == SHORTCUT_MIME_TYPE:
                log_file_event(
                    file_id=drive_file_id,
                    name=file_name,
                    mime=mime_type,
                    action="skipped",
                    reason="shortcut",
                )
                skipped_count += 1
                continue

            if not modified_time:
                log_file_event(
                    file_id=drive_file_id,
                    name=file_name,
                    mime=mime_type,
                    action="skipped",
                    reason="missing_modified_time",
                )
                skipped_count += 1
                continue

            mod_dt = parse_rfc3339_utc(modified_time)
            if (now_utc - mod_dt).total_seconds() < 60:
                log_file_event(
                    file_id=drive_file_id,
                    name=file_name,
                    mime=mime_type,
                    action="skipped",
                    reason="modified_lt_60s",
                )
                skipped_count += 1
                continue

            row = conn.execute(
                "SELECT modified_time FROM ingested WHERE drive_file_id = ?;",
                (drive_file_id,),
            ).fetchone()
            if row is not None and row[0] == modified_time:
                log_file_event(
                    file_id=drive_file_id,
                    name=file_name,
                    mime=mime_type,
                    action="skipped",
                    reason="already_ingested",
                )
                skipped_count += 1
                continue

            spec = resolve_download_spec(mime_type, file_name)
            if spec is None:
                log_file_event(
                    file_id=drive_file_id,
                    name=file_name,
                    mime=mime_type,
                    action="skipped",
                    reason="unsupported_mime",
                )
                skipped_count += 1
                continue

            ext, extra_flags, kind = spec
            month_dir = PROCESSED_DIR / yyyy_mm
            month_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_str = tempfile.mkstemp(prefix=".ingest-", suffix=ext, dir=str(month_dir))
            os.close(fd)
            tmp_path = Path(tmp_str)

            try:
                text, sha256_hex = download_and_extract(
                    drive_file_id=drive_file_id,
                    file_name=file_name,
                    mime_type=mime_type,
                    modified_time=modified_time,
                    ext=ext,
                    extra_flags=extra_flags,
                    kind=kind,
                    tmp_path=tmp_path,
                    gog_env=gog_env,
                )
            except Exception as exc:
                if tmp_path.exists():
                    tmp_path.unlink()
                log_file_event(
                    file_id=drive_file_id,
                    name=file_name,
                    mime=mime_type,
                    action="error",
                    reason=f"download_failed:{type(exc).__name__}",
                    month=yyyy_mm,
                )
                print(f"{utc_now_iso()} ERROR file_id={drive_file_id} {exc}", flush=True)
                error_count += 1
                continue

            try:
                sm_doc_id = push_to_supermemory(
                    sm_cfg=sm_cfg,
                    content=text,
                    drive_file_id=drive_file_id,
                    file_name=file_name,
                    mime_type=mime_type,
                    modified_time=modified_time,
                    processed_month=yyyy_mm,
                    sha256_hex=sha256_hex,
                )
            except Exception as exc:
                if tmp_path.exists():
                    tmp_path.unlink()
                log_file_event(
                    file_id=drive_file_id,
                    name=file_name,
                    mime=mime_type,
                    action="error",
                    reason=f"supermemory_failed:{type(exc).__name__}",
                    sha256_hex=sha256_hex,
                    month=yyyy_mm,
                )
                print(f"{utc_now_iso()} ERROR file_id={drive_file_id} {exc}", flush=True)
                error_count += 1
                continue

            try:
                month_folder_id = ensure_processed_month_folder(
                    processed_parent_id=folders["processed"]["id"],
                    yyyy_mm=yyyy_mm,
                    cache=month_folder_cache,
                    gog_env=gog_env,
                )
                run_gog(
                    ["drive", "move", drive_file_id, "--parent", month_folder_id, "--json"],
                    env=gog_env,
                    parse_json=True,
                )
            except Exception as exc:
                if tmp_path.exists():
                    tmp_path.unlink()
                log_file_event(
                    file_id=drive_file_id,
                    name=file_name,
                    mime=mime_type,
                    action="error",
                    reason=f"drive_move_failed:{type(exc).__name__}",
                    sha256_hex=sha256_hex,
                    sm_doc_id=sm_doc_id,
                    month=yyyy_mm,
                )
                print(f"{utc_now_iso()} ERROR file_id={drive_file_id} {exc}", flush=True)
                error_count += 1
                continue

            try:
                dest_name = f"{sanitize_stem(Path(file_name).stem)}__{drive_file_id[:8]}{ext}"
                dest_path = month_dir / dest_name
                os.replace(tmp_path, dest_path)

                conn.execute(
                    """
                    INSERT INTO ingested (
                        drive_file_id, file_name, mime_type, modified_time,
                        sha256, supermemory_doc_id, ingested_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(drive_file_id) DO UPDATE SET
                        file_name = excluded.file_name,
                        mime_type = excluded.mime_type,
                        modified_time = excluded.modified_time,
                        sha256 = excluded.sha256,
                        supermemory_doc_id = excluded.supermemory_doc_id,
                        ingested_at = excluded.ingested_at;
                    """,
                    (
                        drive_file_id,
                        file_name,
                        mime_type,
                        modified_time,
                        sha256_hex,
                        sm_doc_id,
                        utc_now_iso(),
                    ),
                )
                conn.commit()
            except Exception as exc:
                if tmp_path.exists():
                    tmp_path.unlink()
                print(
                    f"{utc_now_iso()} CRITICAL post-move failure drive_file_id={drive_file_id} "
                    f"supermemory_doc_id={sm_doc_id}: {exc}",
                    flush=True,
                )
                log_file_event(
                    file_id=drive_file_id,
                    name=file_name,
                    mime=mime_type,
                    action="error",
                    reason=f"post_move_failed:{type(exc).__name__}",
                    sha256_hex=sha256_hex,
                    sm_doc_id=sm_doc_id,
                    month=yyyy_mm,
                )
                error_count += 1
                continue

            log_file_event(
                file_id=drive_file_id,
                name=file_name,
                mime=mime_type,
                action="ingested",
                reason="ok",
                sha256_hex=sha256_hex,
                sm_doc_id=sm_doc_id,
                month=yyyy_mm,
            )
            ingested_count += 1
    finally:
        conn.close()

    failed_docs = check_failed_supermemory_docs(sm_cfg)
    print(
        f"{utc_now_iso()} ingest summary total={len(inbox_entries)} "
        f"ingested={ingested_count} skipped={skipped_count} errors={error_count} failed_docs={failed_docs}",
        flush=True,
    )
    return ingested_count, error_count


def main() -> int:
    args = parse_args()
    with sync_lock() as acquired:
        if not acquired:
            print(f"{utc_now_iso()} ingest skipped: sync.lock held", flush=True)
            return 0
        ingested_count, error_count = run_ingest()

    if ingested_count > 0 and not args.no_publish:
        pub_rc = trigger_publish()
        if pub_rc != 0:
            return pub_rc

    return 1 if error_count > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
