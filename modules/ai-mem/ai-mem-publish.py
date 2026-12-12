#!/usr/bin/env python3
"""Phase 3 Supermemory -> local/Drive published markdown index script."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.request
from typing import Any

from ai_mem_common import (
    FOLDER_MIME_TYPE,
    MANIFEST_JSON_PATH,
    PUBLISHED_DIR,
    build_gog_env,
    gog_drive_ls_all,
    load_client_env,
    run_gog,
    sync_lock,
    utc_now_iso,
    verify_drive_folders,
    write_json_atomic,
    write_text_atomic,
)

DOC_CAP = 1000
PAGE_LIMIT = 100
MAX_PAGES = 10
MAX_DOMAIN_FILES = 6
RETRY_BACKOFFS: tuple[float, ...] = (1.0, 2.0)
MAX_HTTP_RETRIES = 2
TOPIC_LINE_RE = re.compile(r"^\[Source:\s*[^|\]]+\|\s*Topic:\s*([^\]]+)\]$")

DOMAIN_SPECS: list[tuple[str, str]] = [
    ("personal.md", "Personal & Preferences"),
    ("career-projects.md", "Career & Projects"),
    ("ops-agents.md", "Ops & Agent Memory"),
    ("drive-notes.md", "Drive & Inbox Notes"),
    ("general.md", "General Memory"),
]
DOMAIN_LABELS = dict(DOMAIN_SPECS)


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(description="Publish Supermemory documents to Drive.")
    parser.add_argument(
        "--now",
        action="store_true",
        help="Run an immediate publish cycle.",
    )
    parser.add_argument(
        "--allow-empty-publish",
        action="store_true",
        help="Allow publishing 0 documents even when prior published domain files exist.",
    )
    return parser.parse_args()


def _post_json_with_retry(
    url: str,
    body: bytes,
    headers: dict[str, str],
    *,
    label: str,
) -> Any:
    """POST JSON to Supermemory with bounded retry on 5xx, URLError, or TimeoutError."""
    last_err: Exception | None = None
    for attempt in range(MAX_HTTP_RETRIES + 1):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310  # internal https URL, explicit timeout
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310  # internal https URL, explicit timeout
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
            last_err = RuntimeError(f"{label} HTTP {exc.code}: {err_body}")
            if 500 <= exc.code < 600 and attempt < MAX_HTTP_RETRIES:
                time.sleep(RETRY_BACKOFFS[min(attempt, len(RETRY_BACKOFFS) - 1)])
                continue
            raise last_err from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_err = RuntimeError(f"{label} failed: {exc}")
            if attempt < MAX_HTTP_RETRIES:
                time.sleep(RETRY_BACKOFFS[min(attempt, len(RETRY_BACKOFFS) - 1)])
                continue
            raise last_err from exc
    raise last_err or RuntimeError(f"{label} failed")


def enumerate_supermemory_docs(sm_cfg: dict[str, str]) -> tuple[list[dict[str, Any]], bool, int]:
    """Paginate POST /v3/documents/list with includeContent=true up to DOC_CAP."""
    docs_by_id: dict[str, dict[str, Any]] = {}
    page = 1
    total_items = 0
    capped = False

    headers = {
        "Authorization": f"Bearer {sm_cfg['SUPERMEMORY_API_KEY']}",
        "Content-Type": "application/json",
    }
    url = f"{sm_cfg['SUPERMEMORY_BASE_URL']}/v3/documents/list"

    while True:
        body = json.dumps(
            {
                "containerTags": [sm_cfg["SUPERMEMORY_CONTAINER_TAG"]],
                "limit": PAGE_LIMIT,
                "page": page,
                "includeContent": True,
            }
        ).encode("utf-8")
        payload = _post_json_with_retry(
            url, body, headers, label="Supermemory /v3/documents/list"
        )

        documents = payload.get("memories") if isinstance(payload, dict) else None
        if not isinstance(documents, list) or not documents:
            break

        for doc in documents:
            if not isinstance(doc, dict):
                continue
            doc_id = doc.get("id")
            if isinstance(doc_id, str) and doc_id and doc_id not in docs_by_id:
                docs_by_id[doc_id] = doc
                if len(docs_by_id) >= DOC_CAP:
                    break

        pagination = payload.get("pagination") if isinstance(payload, dict) else {}
        if isinstance(pagination, dict):
            raw_total = pagination.get("totalItems")
            if isinstance(raw_total, int):
                total_items = raw_total
            total_pages = pagination.get("totalPages")
        else:
            total_pages = None

        if len(docs_by_id) >= DOC_CAP or page >= MAX_PAGES:
            if total_items > len(docs_by_id) or (isinstance(total_pages, int) and total_pages > page):
                capped = True
            break
        if isinstance(total_pages, int) and page >= total_pages:
            break
        page += 1

    if total_items == 0:
        total_items = len(docs_by_id)
    if capped:
        print(
            f"{utc_now_iso()} WARN Supermemory enumeration capped at {DOC_CAP} documents "
            f"(totalItems={total_items})",
            flush=True,
        )

    return list(docs_by_id.values()), capped, total_items


def fetch_supermemory_profile(sm_cfg: dict[str, str]) -> dict[str, Any]:
    """Fetch namespace profile via POST /ns/{tag}/profile."""
    url = f"{sm_cfg['SUPERMEMORY_BASE_URL']}/ns/{sm_cfg['SUPERMEMORY_CONTAINER_TAG']}/profile"
    headers = {
        "Authorization": f"Bearer {sm_cfg['SUPERMEMORY_API_KEY']}",
        "Content-Type": "application/json",
    }
    payload = _post_json_with_retry(
        url, b"{}", headers, label="Supermemory profile"
    )

    profile = payload.get("profile") if isinstance(payload, dict) else None
    return profile if isinstance(profile, dict) else {}


def _doc_meta(doc: dict[str, Any]) -> dict[str, Any]:
    meta = doc.get("metadata")
    return meta if isinstance(meta, dict) else {}


def _doc_system(doc: dict[str, Any]) -> dict[str, Any]:
    system = doc.get("system")
    return system if isinstance(system, dict) else {}


def _doc_created_at(doc: dict[str, Any]) -> str:
    system = _doc_system(doc)
    val = doc.get("createdAt") or system.get("createdAt")
    return val.strip() if isinstance(val, str) and val.strip() else ""


def _doc_updated_at(doc: dict[str, Any]) -> str:
    system = _doc_system(doc)
    val = doc.get("updatedAt") or system.get("updatedAt")
    return val.strip() if isinstance(val, str) and val.strip() else ""


def _doc_status(doc: dict[str, Any]) -> str:
    system = _doc_system(doc)
    val = doc.get("status") or system.get("status")
    return str(val).strip() if val else "unknown"


def doc_date(doc: dict[str, Any]) -> str:
    """Return best-available RFC3339 date string for sorting and display."""
    meta = _doc_meta(doc)
    for val in (meta.get("modified_time"), _doc_created_at(doc), _doc_updated_at(doc)):
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def doc_title(doc: dict[str, Any]) -> str:
    """Resolve a clean, non-truncated heading for a document."""
    meta = _doc_meta(doc)
    file_name = meta.get("file_name")
    if isinstance(file_name, str) and file_name.strip():
        return file_name.strip()

    content = doc.get("content")
    if isinstance(content, str) and content.strip():
        first_line = content.strip().splitlines()[0].strip()
        match = TOPIC_LINE_RE.match(first_line)
        if match:
            return match.group(1).strip()

    custom_id = doc.get("customId")
    if isinstance(custom_id, str) and custom_id.strip():
        cid = custom_id.strip()
        for prefix in ("mem:hermes-user:", "mem:hermes-memory:", "mem:facts-yaml:", "drive:"):
            if cid.startswith(prefix):
                return cid.removeprefix(prefix)
        return cid

    raw_title = doc.get("title")
    if isinstance(raw_title, str) and raw_title.strip():
        cleaned = raw_title.replace("\n", " ").strip()
        if not cleaned.endswith("..."):
            return cleaned

    return str(doc.get("id") or "unknown")


def sort_docs_desc(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort docs deterministically by (date desc, id asc)."""
    by_id = sorted(docs, key=lambda d: str(d.get("id") or ""))
    by_id.sort(key=doc_date, reverse=True)
    return by_id


def classify_doc_domain(doc: dict[str, Any]) -> str:
    """Map a document to its domain filename, keeping total domain files <= MAX_DOMAIN_FILES."""
    custom_id = str(doc.get("customId") or "")
    meta = _doc_meta(doc)

    if custom_id.startswith("mem:hermes-user:"):
        return "personal.md"
    if custom_id.startswith("mem:facts-yaml:"):
        return "career-projects.md"
    if custom_id.startswith("mem:hermes-memory:"):
        return "ops-agents.md"
    if custom_id.startswith("drive:") or meta.get("source") == "google-drive":
        return "drive-notes.md"
    return "general.md"


def group_docs_by_domain(docs: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Group docs into domain .md files (<= MAX_DOMAIN_FILES) sorted deterministically."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for doc in docs:
        fname = classify_doc_domain(doc)
        grouped.setdefault(fname, []).append(doc)

    for fname, bucket in grouped.items():
        grouped[fname] = sort_docs_desc(bucket)

    return grouped


def render_domain_file(filename: str, docs: list[dict[str, Any]]) -> str:
    """Render a domain Markdown file with full, non-truncated document content."""
    label = DOMAIN_LABELS.get(filename, filename.removesuffix(".md"))
    lines: list[str] = [
        f"# AI Memory — {label}",
        "",
        f"Documents: {len(docs)}",
        "",
    ]

    for doc in docs:
        doc_id = str(doc.get("id") or "unknown")
        custom_id = doc.get("customId")
        meta = _doc_meta(doc)
        title = doc_title(doc)
        d_date = doc_date(doc) or "unknown"
        status = _doc_status(doc)
        doc_type = str(doc.get("type") or "unknown")
        drive_url = meta.get("drive_url") or doc.get("url")

        content = doc.get("content")
        summary = doc.get("summary")
        if isinstance(content, str) and content.strip():
            body_text = content.strip()
        elif isinstance(summary, str) and summary.strip():
            body_text = summary.strip()
        elif status == "failed":
            body_text = "_Document processing failed (no content stored)._"
        else:
            body_text = "_Content pending extraction._"

        lines.append(f"## {title}")
        lines.append(f"- **ID:** `{doc_id}`")
        if isinstance(custom_id, str) and custom_id.strip():
            lines.append(f"- **Custom ID:** `{custom_id.strip()}`")
        lines.append(f"- **Date:** {d_date}")
        lines.append(f"- **Status:** {status}")
        lines.append(f"- **Type:** {doc_type}")
        if isinstance(drive_url, str) and drive_url.strip():
            lines.append(f"- **Source:** [Drive file]({drive_url.strip()})")
        lines.append("")
        lines.append(body_text)
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_profile_file(profile: dict[str, Any]) -> str:
    """Render 01-PROFILE.md deterministically without volatile timestamps."""
    raw_static = profile.get("static")
    static_items: list[Any] = raw_static if isinstance(raw_static, list) else []
    raw_dynamic = profile.get("dynamic")
    dynamic_items: list[Any] = raw_dynamic if isinstance(raw_dynamic, list) else []
    raw_buckets = profile.get("buckets")
    buckets: dict[Any, Any] = raw_buckets if isinstance(raw_buckets, dict) else {}

    def _sorted_memories(items: list[Any]) -> list[str]:
        pairs: list[tuple[str, str]] = []
        for item in items:
            if isinstance(item, dict):
                mem = item.get("memory")
                mid = str(item.get("id") or "")
                if isinstance(mem, str) and mem.strip():
                    pairs.append((mem.strip(), mid))
        pairs.sort()
        return [mem for mem, _ in pairs]

    static_lines = _sorted_memories(static_items)
    dynamic_lines = _sorted_memories(dynamic_items)

    lines: list[str] = [
        "# AI Memory — Profile",
        "",
        f"Static facts: {len(static_lines)} | Dynamic context: {len(dynamic_lines)} | Buckets: {len(buckets)}",
        "",
        "## Static Facts",
        "",
    ]
    if static_lines:
        lines.extend(f"- {m}" for m in static_lines)
    else:
        lines.append("_No static facts recorded._")

    lines.extend(["", "## Dynamic Context", ""])
    if dynamic_lines:
        lines.extend(f"- {m}" for m in dynamic_lines)
    else:
        lines.append("_No dynamic context recorded._")

    if buckets:
        lines.extend(["", "## Buckets", ""])
        for bname in sorted(buckets):
            b_items = buckets[bname] if isinstance(buckets[bname], list) else []
            b_lines = _sorted_memories(b_items)
            lines.append(f"### {bname} ({len(b_lines)})")
            lines.append("")
            if b_lines:
                lines.extend(f"- {m}" for m in b_lines)
            else:
                lines.append("_Empty bucket._")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _date_range_label(docs: list[dict[str, Any]]) -> str:
    dates = [d[:10] for doc in docs if (d := doc_date(doc))]
    if not dates:
        return "unknown"
    lo, hi = min(dates), max(dates)
    return lo if lo == hi else f"{lo} .. {hi}"


def render_index_file(
    all_docs: list[dict[str, Any]],
    grouped: dict[str, list[dict[str, Any]]],
    *,
    capped: bool,
    total_items: int,
) -> str:
    """Render 00-INDEX.md without volatile timestamps."""
    ordered_files = [fname for fname, _ in DOMAIN_SPECS if fname in grouped]
    for fname in sorted(grouped):
        if fname not in ordered_files:
            ordered_files.append(fname)

    lines: list[str] = [
        "# AI Memory — Published Index",
        "",
        f"Total documents: {len(all_docs)} | Domain files: {len(ordered_files)} | Total published files: {len(ordered_files) + 2}",
        "",
        "User profile lives in [01-PROFILE.md](01-PROFILE.md); full memory entries live in the domain files below.",
    ]
    if capped:
        lines.append(
            f"> **Note:** Enumeration capped at {DOC_CAP} documents "
            f"(server reported totalItems={total_items})."
        )
    lines.extend(
        [
            "",
            "## Domain Files",
            "",
            "| File | Domain | Documents | Date Range |",
            "| --- | --- | ---: | --- |",
            "| [01-PROFILE.md](01-PROFILE.md) | User Profile | — | — |",
        ]
    )
    for fname in ordered_files:
        bucket = grouped[fname]
        label = DOMAIN_LABELS.get(fname, fname.removesuffix(".md"))
        lines.append(f"| [{fname}]({fname}) | {label} | {len(bucket)} | {_date_range_label(bucket)} |")

    lines.extend(["", "## Recent Documents (Top 10)", ""])
    recent_docs = sort_docs_desc(all_docs)[:10]
    if not recent_docs:
        lines.append("_No documents published yet._")
    else:
        for doc in recent_docs:
            doc_id = str(doc.get("id") or "unknown")
            meta = _doc_meta(doc)
            title = doc_title(doc)
            d_short = (doc_date(doc)[:10]) or "unknown"
            drive_url = meta.get("drive_url") or doc.get("url")
            source_part = (
                f" — [Drive]({drive_url.strip()})"
                if isinstance(drive_url, str) and drive_url.strip()
                else ""
            )
            lines.append(f"- **{title}** (`{doc_id}`) — {d_short}{source_part}")

    lines.append("")
    return "\n".join(lines)


def extract_uploaded_file_id(payload: Any, fallback_id: str | None = None) -> str:
    """Extract Drive file ID from gog drive upload --json output."""
    if isinstance(payload, dict):
        if isinstance(payload.get("id"), str) and payload["id"]:
            return payload["id"]
        for key in ("file", "result", "data"):
            nested = payload.get(key)
            if isinstance(nested, dict) and isinstance(nested.get("id"), str) and nested["id"]:
                return nested["id"]
    if fallback_id:
        return fallback_id
    raise RuntimeError(f"Unexpected gog drive upload JSON shape: {payload!r}")


def load_manifest() -> dict[str, dict[str, str]]:
    """Load .state/manifest.json if present."""
    if not MANIFEST_JSON_PATH.exists():
        return {}
    data = json.loads(MANIFEST_JSON_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {}
    return {
        k: v
        for k, v in data.items()
        if isinstance(k, str) and isinstance(v, dict)
    }


def run_publish(*, allow_empty_publish: bool = False) -> int:
    """Execute one publish cycle while holding sync.lock."""
    gog_env = build_gog_env()
    sm_cfg = load_client_env()
    folders = verify_drive_folders(gog_env)
    published_folder_id = folders["published"]["id"]

    all_docs, capped, total_items = enumerate_supermemory_docs(sm_cfg)
    live_entries = [
        entry
        for entry in gog_drive_ls_all(parent_id=published_folder_id, env=gog_env)
        if not entry.get("trashed", False)
        and entry.get("mimeType") != FOLDER_MIME_TYPE
        and isinstance(entry.get("id"), str)
        and entry["id"]
    ]
    live_by_id = {entry["id"]: entry for entry in live_entries}
    live_by_name = {
        str(entry.get("name")): entry
        for entry in live_entries
        if isinstance(entry.get("name"), str)
    }
    old_manifest = load_manifest()

    meta_files = {"00-INDEX.md", "01-PROFILE.md"}
    prior_manifest_domains = [k for k in old_manifest if k not in meta_files]
    prior_drive_domains = [
        str(entry.get("name"))
        for entry in live_entries
        if isinstance(entry.get("name"), str) and entry.get("name") not in meta_files
    ]
    prior_local_domains = (
        [p.name for p in PUBLISHED_DIR.glob("*.md") if p.name not in meta_files]
        if PUBLISHED_DIR.exists()
        else []
    )
    if (
        len(all_docs) == 0
        and not allow_empty_publish
        and (prior_manifest_domains or prior_drive_domains or prior_local_domains)
    ):
        print(
            f"{utc_now_iso()} ERROR publish aborted: Supermemory returned 0 docs while "
            f"existing published domain files exist (manifest={len(prior_manifest_domains)}, "
            f"drive={len(prior_drive_domains)}, local={len(prior_local_domains)}). "
            "Refusing to wipe local/Drive published files; pass --allow-empty-publish to override.",
            flush=True,
        )
        return 1

    profile = fetch_supermemory_profile(sm_cfg)
    grouped = group_docs_by_domain(all_docs)

    rendered: dict[str, str] = {}
    for fname, bucket in grouped.items():
        rendered[fname] = render_domain_file(fname, bucket)
    rendered["01-PROFILE.md"] = render_profile_file(profile)
    rendered["00-INDEX.md"] = render_index_file(
        all_docs, grouped, capped=capped, total_items=total_items
    )

    PUBLISHED_DIR.mkdir(parents=True, exist_ok=True)
    for fname, content in rendered.items():
        target_path = PUBLISHED_DIR / fname
        if target_path.exists() and target_path.read_text(encoding="utf-8") == content:
            continue
        write_text_atomic(target_path, content)

    for existing in PUBLISHED_DIR.glob("*.md"):
        if existing.name not in rendered:
            existing.unlink()
    new_manifest: dict[str, dict[str, str]] = {}
    uploaded_count = 0
    skipped_count = 0
    upload_errors = 0

    for fname in sorted(rendered.keys()):
        local_path = PUBLISHED_DIR / fname
        sha256_hex = hashlib.sha256(rendered[fname].encode("utf-8")).hexdigest()
        prev_entry = old_manifest.get(fname, {})
        prev_id = prev_entry.get("drive_file_id")

        if (
            prev_entry.get("sha256") == sha256_hex
            and isinstance(prev_id, str)
            and prev_id in live_by_id
        ):
            new_manifest[fname] = {"drive_file_id": prev_id, "sha256": sha256_hex}
            skipped_count += 1
            continue

        replace_id: str | None = None
        if isinstance(prev_id, str) and prev_id in live_by_id:
            replace_id = prev_id
        elif fname in live_by_name:
            replace_id = live_by_name[fname]["id"]

        upload_args = ["drive", "upload", str(local_path)]
        if replace_id:
            upload_args.extend(["--replace", replace_id])
        else:
            upload_args.extend(["--parent", published_folder_id])
        upload_args.extend(["--name", fname, "--mime-type", "text/markdown", "--json"])

        try:
            resp_payload = run_gog(upload_args, env=gog_env, parse_json=True)
            drive_file_id = extract_uploaded_file_id(resp_payload, fallback_id=replace_id)
            new_manifest[fname] = {"drive_file_id": drive_file_id, "sha256": sha256_hex}
            uploaded_count += 1
        except Exception as exc:
            upload_errors += 1
            print(f"{utc_now_iso()} ERROR upload failed file={fname}: {exc}", flush=True)
            if isinstance(prev_id, str) and prev_id in live_by_id:
                new_manifest[fname] = {
                    "drive_file_id": prev_id,
                    "sha256": str(prev_entry.get("sha256") or ""),
                }

    if new_manifest != old_manifest or not MANIFEST_JSON_PATH.exists():
        write_json_atomic(MANIFEST_JSON_PATH, new_manifest)

    pruned_count = 0
    prune_errors = 0
    if upload_errors == 0:
        active_ids = {
            entry["drive_file_id"]
            for entry in new_manifest.values()
            if entry.get("drive_file_id")
        }
        for entry in live_entries:
            stale_id = entry["id"]
            if stale_id not in active_ids:
                try:
                    run_gog(
                        ["drive", "delete", stale_id, "--force"],
                        env=gog_env,
                        parse_json=False,
                    )
                    pruned_count += 1
                except Exception as exc:
                    prune_errors += 1
                    print(
                        f"{utc_now_iso()} ERROR prune failed file_id={stale_id}: {exc}",
                        flush=True,
                    )

    print(
        f"{utc_now_iso()} publish summary docs={len(all_docs)} files={len(rendered)} "
        f"uploaded={uploaded_count} skipped={skipped_count} pruned={pruned_count} "
        f"errors={upload_errors + prune_errors}",
        flush=True,
    )
    return 1 if (upload_errors + prune_errors) > 0 else 0


def main() -> int:
    args = parse_args()
    with sync_lock() as acquired:
        if not acquired:
            print(f"{utc_now_iso()} publish skipped: sync.lock held", flush=True)
            return 0
        return run_publish(allow_empty_publish=args.allow_empty_publish)


if __name__ == "__main__":
    sys.exit(main())
