"""Unit tests for modules/ai-mem scripts (stdlib unittest, pytest-compatible)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
AI_MEM_DIR = REPO_ROOT / "modules" / "ai-mem"
if str(AI_MEM_DIR) not in sys.path:
    sys.path.insert(0, str(AI_MEM_DIR))


def _load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, AI_MEM_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ai_mem_common = _load_module("ai_mem_common_under_test", "ai_mem_common.py")
ai_mem_ingest = _load_module("ai_mem_ingest_under_test", "ai-mem-ingest.py")
ai_mem_publish = _load_module("ai_mem_publish_under_test", "ai-mem-publish.py")
ai_mem_backup = _load_module("ai_mem_backup_under_test", "ai-mem-backup-drive.py")
ai_mem_sync = _load_module("ai_mem_repo_sync_under_test", "ai-mem-repo-sync-drive.py")


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *exc) -> bool:
        return False


class AiMemIngestTests(unittest.TestCase):
    def test_split_short_content_unchanged(self) -> None:
        text = "Short note under budget."
        chunks = ai_mem_ingest.split_content_chunks(text, "note.md")
        self.assertEqual(chunks, [text])

    def test_split_multi_paragraph_respects_max_doc_bytes_and_headers(self) -> None:
        paras = [f"Paragraph {i}: " + ("word " * 110) for i in range(6)]
        content = "\n\n".join(paras)
        self.assertGreater(len(content.encode("utf-8")), ai_mem_ingest.MAX_DOC_BYTES)

        chunks = ai_mem_ingest.split_content_chunks(content, "long-note.md")
        self.assertGreater(len(chunks), 1)
        for idx, chunk in enumerate(chunks, 1):
            self.assertLessEqual(len(chunk.encode("utf-8")), ai_mem_ingest.MAX_DOC_BYTES)
            self.assertTrue(chunk.startswith(f"[Part {idx}/{len(chunks)} of long-note.md]\n\n"))

    def test_split_multibyte_utf8_long_line_never_exceeds_budget(self) -> None:
        # 4-byte emoji + 2-byte accented char in a single unbroken line > MAX_DOC_BYTES
        content = ("é🚀" * 700).strip()
        chunks = ai_mem_ingest.split_content_chunks(content, "utf8.txt")
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk.encode("utf-8")), ai_mem_ingest.MAX_DOC_BYTES)
            # Every chunk must remain valid UTF-8
            chunk.encode("utf-8").decode("utf-8")

    def test_check_failed_supermemory_docs_counts_only_failed(self) -> None:
        cfg = {
            "SUPERMEMORY_BASE_URL": "http://127.0.0.1:6767",
            "SUPERMEMORY_API_KEY": "test-key",
            "SUPERMEMORY_CONTAINER_TAG": "drive-ai-memory",
        }
        payload = {
            "documents": [
                {"id": "d1", "customId": "drive:1", "status": "done", "title": "ok"},
                {"id": "d2", "customId": "drive:2", "status": "failed", "title": "bad-1"},
                {"id": "d3", "customId": "drive:3", "status": "failed", "title": "bad-2"},
            ]
        }
        with (
            mock.patch.object(urllib.request, "urlopen", return_value=_FakeHTTPResponse(payload)),
            mock.patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            failed = ai_mem_ingest.check_failed_supermemory_docs(cfg)
        self.assertEqual(failed, 2)
        self.assertIn("supermemory_failed_doc", out.getvalue())
        self.assertIn("bad-1", out.getvalue())

    def test_check_failed_supermemory_docs_handles_network_error(self) -> None:
        cfg = {
            "SUPERMEMORY_BASE_URL": "http://127.0.0.1:6767",
            "SUPERMEMORY_API_KEY": "test-key",
            "SUPERMEMORY_CONTAINER_TAG": "drive-ai-memory",
        }
        with (
            mock.patch.object(urllib.request, "urlopen", side_effect=urllib.error.URLError("down")),
            mock.patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            failed = ai_mem_ingest.check_failed_supermemory_docs(cfg)
        self.assertEqual(failed, 0)
        self.assertIn("WARN failed_doc_check", out.getvalue())

    def test_split_content_chunks_over_100_parts_respects_max_bytes(self) -> None:
        content = "\n\n".join(f"line {i:03d} " + ("x" * 90) for i in range(130))
        chunks = ai_mem_ingest.split_content_chunks(content, "huge-doc.md", max_bytes=200)
        self.assertGreaterEqual(len(chunks), 100)
        for chunk in chunks:
            self.assertLessEqual(len(chunk.encode("utf-8")), 200)

    def test_trigger_publish_runs_script_directly_without_systemctl(self) -> None:
        fake_proc = mock.Mock(returncode=0)
        with mock.patch.object(subprocess, "run", return_value=fake_proc) as run_mock:
            rc = ai_mem_ingest.trigger_publish()
        self.assertEqual(rc, 0)
        run_mock.assert_called_once()
        cmd = run_mock.call_args.args[0]
        self.assertNotIn("systemctl", cmd)
        self.assertTrue(cmd[1].endswith("ai-mem-publish.py"))
        self.assertIn("--now", cmd)

    def test_run_ingest_skips_missing_file_id_and_invalid_modified_time(self) -> None:
        mem_conn = sqlite3.connect(":memory:")
        mem_conn.execute(ai_mem_ingest.INGESTED_TABLE_SCHEMA)
        entries = [
            {"id": "", "name": "no-id.md", "mimeType": "text/plain", "modifiedTime": "2026-12-01T00:00:00Z"},
            {"id": "fid-bad-ts", "name": "bad-ts.md", "mimeType": "text/plain", "modifiedTime": "not-a-timestamp"},
        ]
        with (
            mock.patch.object(ai_mem_ingest, "build_gog_env", return_value={}),
            mock.patch.object(
                ai_mem_ingest,
                "load_client_env",
                return_value={
                    "SUPERMEMORY_BASE_URL": "http://127.0.0.1:6767",
                    "SUPERMEMORY_API_KEY": "k",
                    "SUPERMEMORY_CONTAINER_TAG": "t",
                },
            ),
            mock.patch.object(ai_mem_ingest, "verify_drive_folders", return_value={"inbox": {"id": "in1"}}),
            mock.patch.object(ai_mem_ingest, "gog_drive_ls_all", return_value=entries),
            mock.patch.object(ai_mem_ingest, "open_ingested_db", return_value=mem_conn),
            mock.patch.object(ai_mem_ingest, "check_failed_supermemory_docs", return_value=0),
            mock.patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            ingested, errors = ai_mem_ingest.run_ingest()
        self.assertEqual((ingested, errors), (0, 0))
        stdout = out.getvalue()
        self.assertIn("reason=missing_file_id", stdout)
        self.assertIn("reason=invalid_modified_time", stdout)

    def test_run_ingest_end_to_end_and_error_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            processed_dir = tmp_path / "processed"
            db_path = tmp_path / "state" / "ingested.db"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(db_path)
            conn.execute(ai_mem_ingest.INGESTED_TABLE_SCHEMA)
            conn.execute(
                "INSERT INTO ingested (drive_file_id, file_name, mime_type, modified_time, sha256, supermemory_doc_id, ingested_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?);",
                ("fid-already", "done.txt", "text/plain", "2026-12-01T00:00:00Z", "abc", "sm0", "2026-12-01T00:01:00Z"),
            )
            conn.commit()
            conn.close()

            entries = [
                {"id": "fid-folder", "name": "sub", "mimeType": ai_mem_ingest.FOLDER_MIME_TYPE, "modifiedTime": "2026-12-01T00:00:00Z"},
                {"id": "fid-shortcut", "name": "link", "mimeType": ai_mem_ingest.SHORTCUT_MIME_TYPE, "modifiedTime": "2026-12-01T00:00:00Z"},
                {"id": "fid-trashed", "name": "old.txt", "mimeType": "text/plain", "modifiedTime": "2026-12-01T00:00:00Z", "trashed": True},
                {"id": "fid-recent", "name": "fresh.txt", "mimeType": "text/plain", "modifiedTime": "2026-12-10T11:59:30Z"},
                {"id": "fid-already", "name": "done.txt", "mimeType": "text/plain", "modifiedTime": "2026-12-01T00:00:00Z"},
                {"id": "fid-bin", "name": "blob.bin", "mimeType": "application/octet-stream", "modifiedTime": "2026-12-01T00:00:00Z"},
                {"id": "fid-ok", "name": "note one.txt", "mimeType": "text/plain", "modifiedTime": "2026-12-01T00:00:00Z"},
                {"id": "fid-sm-err", "name": "fail.txt", "mimeType": "text/plain", "modifiedTime": "2026-12-01T00:00:00Z"},
            ]
            fixed_now = ai_mem_common.parse_rfc3339_utc("2026-12-10T12:00:00Z")

            def fake_run_gog(args, env=None, *, parse_json=True, timeout=120):
                if args[:2] == ["drive", "download"]:
                    out_idx = args.index("--out") + 1
                    Path(args[out_idx]).write_text("Remember this note.", encoding="utf-8")
                    return ""
                if args[:2] == ["drive", "ls"]:
                    return {"files": []}
                if args[:2] == ["drive", "mkdir"]:
                    return {"id": "month-2026-12"}
                if args[:2] == ["drive", "move"]:
                    return {"id": args[2]}
                raise AssertionError(f"Unexpected gog call: {args}")

            post_calls = 0

            def fake_urlopen(req, timeout=30):
                nonlocal post_calls
                if req.full_url.endswith("/v3/documents"):
                    post_calls += 1
                    if post_calls == 1:
                        return _FakeHTTPResponse({"id": "sm-doc-1"})
                    raise urllib.error.URLError("supermemory down")
                if req.full_url.endswith("/v3/documents/list"):
                    return _FakeHTTPResponse({"memories": []})
                raise AssertionError(f"Unexpected URL: {req.full_url}")

            with (
                mock.patch.object(ai_mem_ingest, "PROCESSED_DIR", processed_dir),
                mock.patch.object(ai_mem_ingest, "INGESTED_DB_PATH", db_path),
                mock.patch.object(ai_mem_ingest, "utc_now", return_value=fixed_now),
                mock.patch.object(ai_mem_ingest, "build_gog_env", return_value={}),
                mock.patch.object(
                    ai_mem_ingest,
                    "load_client_env",
                    return_value={
                        "SUPERMEMORY_BASE_URL": "http://127.0.0.1:6767",
                        "SUPERMEMORY_API_KEY": "k",
                        "SUPERMEMORY_CONTAINER_TAG": "t",
                    },
                ),
                mock.patch.object(
                    ai_mem_ingest,
                    "verify_drive_folders",
                    return_value={"inbox": {"id": "in1"}, "processed": {"id": "proc1"}},
                ),
                mock.patch.object(ai_mem_ingest, "gog_drive_ls_all", return_value=entries),
                mock.patch.object(ai_mem_ingest, "run_gog", side_effect=fake_run_gog) as gog_mock,
                mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen),
                mock.patch("sys.stdout", new_callable=io.StringIO) as out,
            ):
                ingested, errors = ai_mem_ingest.run_ingest()

            self.assertEqual((ingested, errors), (1, 1))
            month_dir = processed_dir / "2026-12"
            archived = list(month_dir.iterdir())
            self.assertEqual([f.name for f in archived], ["note_one__fid-ok.txt"])
            self.assertFalse(any(f.name.startswith(".ingest-") for f in archived))

            verify_conn = sqlite3.connect(db_path)
            try:
                rows = verify_conn.execute(
                    "SELECT drive_file_id, supermemory_doc_id FROM ingested ORDER BY drive_file_id;"
                ).fetchall()
            finally:
                verify_conn.close()
            self.assertEqual(rows, [("fid-already", "sm0"), ("fid-ok", "sm-doc-1")])
            move_calls = [c.args[0] for c in gog_mock.call_args_list if c.args[0][:2] == ["drive", "move"]]
            self.assertEqual(move_calls, [["drive", "move", "fid-ok", "--parent", "month-2026-12", "--json"]])
            stdout = out.getvalue()
            self.assertIn("reason=modified_lt_60s", stdout)
            self.assertIn("reason=already_ingested", stdout)
            self.assertIn("reason=unsupported_mime", stdout)
            self.assertIn("reason=supermemory_failed:RuntimeError", stdout)


class AiMemPublishTests(unittest.TestCase):
    def test_zero_doc_wipe_guard_refuses_delete_without_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pub_dir = Path(tmp) / "published"
            pub_dir.mkdir(parents=True)
            domain_file = pub_dir / "personal.md"
            domain_file.write_text("# Personal\n", encoding="utf-8")
            manifest_path = Path(tmp) / "manifest.json"
            manifest_path.write_text(
                json.dumps({"personal.md": {"drive_file_id": "d1", "sha256": "abc"}}),
                encoding="utf-8",
            )
            live_entries = [{"id": "d1", "name": "personal.md", "mimeType": "text/markdown"}]

            with (
                mock.patch.object(ai_mem_publish, "PUBLISHED_DIR", pub_dir),
                mock.patch.object(ai_mem_publish, "MANIFEST_JSON_PATH", manifest_path),
                mock.patch.object(ai_mem_publish, "build_gog_env", return_value={}),
                mock.patch.object(
                    ai_mem_publish,
                    "load_client_env",
                    return_value={
                        "SUPERMEMORY_BASE_URL": "http://127.0.0.1:6767",
                        "SUPERMEMORY_API_KEY": "k",
                        "SUPERMEMORY_CONTAINER_TAG": "t",
                    },
                ),
                mock.patch.object(
                    ai_mem_publish, "verify_drive_folders", return_value={"published": {"id": "p1"}}
                ),
                mock.patch.object(
                    ai_mem_publish, "enumerate_supermemory_docs", return_value=([], False, 0)
                ),
                mock.patch.object(ai_mem_publish, "gog_drive_ls_all", return_value=live_entries),
                mock.patch.object(ai_mem_publish, "run_gog") as run_gog_mock,
                mock.patch("sys.stdout", new_callable=io.StringIO) as out,
            ):
                rc = ai_mem_publish.run_publish()
                self.assertEqual(rc, 1)
                self.assertTrue(domain_file.exists())
                run_gog_mock.assert_not_called()
                self.assertIn("--allow-empty-publish", out.getvalue())

                # Override explicitly permits empty publish and prunes Drive + local.
                with (
                    mock.patch.object(
                        ai_mem_publish, "fetch_supermemory_profile", return_value={}
                    ),
                    mock.patch.object(
                        ai_mem_publish,
                        "run_gog",
                        side_effect=[{"id": "idx1"}, {"id": "prof1"}, ""],
                    ) as override_gog,
                ):
                    rc_override = ai_mem_publish.run_publish(allow_empty_publish=True)
                self.assertEqual(rc_override, 0)
                self.assertFalse(domain_file.exists())
                delete_calls = [
                    c for c in override_gog.call_args_list if c.args[0][:2] == ["drive", "delete"]
                ]
                self.assertEqual(len(delete_calls), 1)

    def test_retry_on_5xx_and_timeout_succeeds_while_4xx_fails_fast(self) -> None:
        cfg = {
            "SUPERMEMORY_BASE_URL": "http://127.0.0.1:6767",
            "SUPERMEMORY_API_KEY": "k",
            "SUPERMEMORY_CONTAINER_TAG": "t",
        }
        err_502 = urllib.error.HTTPError("http://127.0.0.1/v3/documents/list", 502, "bad gw", Message(), None)
        err_400 = urllib.error.HTTPError("http://127.0.0.1/ns/t/profile", 400, "bad req", Message(), None)

        with (
            mock.patch.object(ai_mem_publish.time, "sleep") as sleep_mock,
            mock.patch.object(
                urllib.request,
                "urlopen",
                side_effect=[
                    err_502,
                    _FakeHTTPResponse({"memories": [{"id": "m1", "content": "ok"}], "pagination": {"totalPages": 1, "totalItems": 1}}),
                ],
            ),
        ):
            docs, capped, total = ai_mem_publish.enumerate_supermemory_docs(cfg)
        self.assertEqual(len(docs), 1)
        self.assertFalse(capped)
        self.assertEqual(total, 1)
        sleep_mock.assert_called_once()

        with (
            mock.patch.object(ai_mem_publish.time, "sleep") as sleep_prof,
            mock.patch.object(
                urllib.request,
                "urlopen",
                side_effect=[
                    urllib.error.URLError("temp"),
                    TimeoutError("timed out"),
                    _FakeHTTPResponse({"profile": {"static": [{"id": "1", "memory": "fact"}]}}),
                ],
            ),
        ):
            prof = ai_mem_publish.fetch_supermemory_profile(cfg)
        self.assertIn("static", prof)
        self.assertEqual(sleep_prof.call_count, 2)

        with (
            mock.patch.object(ai_mem_publish.time, "sleep") as sleep_4xx,
            mock.patch.object(urllib.request, "urlopen", side_effect=err_400),
            self.assertRaises(RuntimeError),
        ):
            ai_mem_publish.fetch_supermemory_profile(cfg)
        sleep_4xx.assert_not_called()

    def test_enumerate_supermemory_docs_pagination_dedup_and_cap(self) -> None:
        cfg = {
            "SUPERMEMORY_BASE_URL": "http://127.0.0.1:6767",
            "SUPERMEMORY_API_KEY": "k",
            "SUPERMEMORY_CONTAINER_TAG": "t",
        }
        p1 = _FakeHTTPResponse(
            {
                "memories": [{"id": "d1", "content": "a"}, {"id": "d2", "content": "b"}],
                "pagination": {"totalPages": 2, "totalItems": 3},
            }
        )
        p2 = _FakeHTTPResponse(
            {
                "memories": [{"id": "d2", "content": "dup"}, {"id": "d3", "content": "c"}],
                "pagination": {"totalPages": 2, "totalItems": 3},
            }
        )
        with mock.patch.object(urllib.request, "urlopen", side_effect=[p1, p2]):
            docs, capped, total = ai_mem_publish.enumerate_supermemory_docs(cfg)
        self.assertEqual([d["id"] for d in docs], ["d1", "d2", "d3"])
        self.assertFalse(capped)
        self.assertEqual(total, 3)

        p_cap = _FakeHTTPResponse(
            {
                "memories": [{"id": "x1"}, {"id": "x2"}, {"id": "x3"}],
                "pagination": {"totalPages": 5, "totalItems": 10},
            }
        )
        with (
            mock.patch.object(ai_mem_publish, "DOC_CAP", 2),
            mock.patch.object(urllib.request, "urlopen", return_value=p_cap),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            docs_capped, is_capped, total_capped = ai_mem_publish.enumerate_supermemory_docs(cfg)
        self.assertEqual(len(docs_capped), 2)
        self.assertTrue(is_capped)
        self.assertEqual(total_capped, 10)

    def test_classify_doc_domain_and_render_helpers(self) -> None:
        self.assertEqual(ai_mem_publish.classify_doc_domain({"customId": "mem:hermes-user:1"}), "personal.md")
        self.assertEqual(ai_mem_publish.classify_doc_domain({"customId": "mem:facts-yaml:1"}), "career-projects.md")
        self.assertEqual(ai_mem_publish.classify_doc_domain({"customId": "mem:hermes-memory:1"}), "ops-agents.md")
        self.assertEqual(ai_mem_publish.classify_doc_domain({"customId": "drive:f1"}), "drive-notes.md")
        self.assertEqual(
            ai_mem_publish.classify_doc_domain({"customId": "other", "metadata": {"source": "google-drive"}}),
            "drive-notes.md",
        )
        self.assertEqual(ai_mem_publish.classify_doc_domain({"customId": "misc"}), "general.md")

        docs = [
            {
                "id": "d1",
                "customId": "drive:f1",
                "type": "text",
                "status": "done",
                "content": "[Source: google-drive | Topic: Design Doc]\nFull body",
                "metadata": {"file_name": "design.md", "modified_time": "2026-12-01T10:00:00Z", "drive_url": "https://drive.google.com/file/d/f1/view"},
            },
            {
                "id": "d2",
                "status": "failed",
                "createdAt": "2026-12-02T10:00:00Z",
            },
            {
                "id": "d3",
                "summary": "Brief summary",
                "updatedAt": "2026-12-03T10:00:00Z",
            },
        ]
        domain_md = ai_mem_publish.render_domain_file("drive-notes.md", docs)
        self.assertIn("# AI Memory — Drive & Inbox Notes", domain_md)
        self.assertIn("## design.md", domain_md)
        self.assertIn("[Drive file](https://drive.google.com/file/d/f1/view)", domain_md)
        self.assertIn("_Document processing failed (no content stored)._", domain_md)
        self.assertIn("Brief summary", domain_md)

        profile_md = ai_mem_publish.render_profile_file(
            {
                "static": [{"id": "2", "memory": "Beta"}, {"id": "1", "memory": "Alpha"}],
                "dynamic": [{"id": "3", "memory": "Current task"}],
                "buckets": {"work": [{"id": "4", "memory": "NixOS"}], "empty": []},
            }
        )
        self.assertLess(profile_md.index("- Alpha"), profile_md.index("- Beta"))
        self.assertIn("### work (1)", profile_md)
        self.assertIn("_Empty bucket._", profile_md)
        self.assertIn("_No static facts recorded._", ai_mem_publish.render_profile_file({}))

        grouped = {"drive-notes.md": docs}
        index_md = ai_mem_publish.render_index_file(docs, grouped, capped=True, total_items=1500)
        self.assertIn("Enumeration capped at 1000 documents (server reported totalItems=1500).", index_md)
        self.assertIn("2026-12-01 .. 2026-12-03", index_md)
        self.assertIn("[drive-notes.md](drive-notes.md)", index_md)
        self.assertIn("_No documents published yet._", ai_mem_publish.render_index_file([], {}, capped=False, total_items=0))

    def test_run_publish_prunes_stale_local_and_drive_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pub_dir = Path(tmp) / "published"
            pub_dir.mkdir(parents=True)
            (pub_dir / "stale-old.md").write_text("stale\n", encoding="utf-8")

            doc = {"id": "d1", "customId": "mem:hermes-user:u1", "content": "User likes tea", "createdAt": "2026-12-05T00:00:00Z"}
            personal_md = ai_mem_publish.render_domain_file("personal.md", [doc])
            personal_sha = ai_mem_publish.hashlib.sha256(personal_md.encode("utf-8")).hexdigest()

            manifest_path = Path(tmp) / "manifest.json"
            manifest_path.write_text(
                json.dumps({"personal.md": {"drive_file_id": "id-personal", "sha256": personal_sha}}),
                encoding="utf-8",
            )
            live_entries = [
                {"id": "id-personal", "name": "personal.md", "mimeType": "text/markdown"},
                {"id": "id-index", "name": "00-INDEX.md", "mimeType": "text/markdown"},
                {"id": "id-stale-drive", "name": "stale-old.md", "mimeType": "text/markdown"},
            ]

            def fake_run_gog(args, env=None, *, parse_json=True, timeout=120):
                if args[:2] == ["drive", "upload"]:
                    if "--replace" in args:
                        return {"id": args[args.index("--replace") + 1]}
                    name = args[args.index("--name") + 1]
                    return {"id": f"up-{name}"}
                if args[:2] == ["drive", "delete"]:
                    return ""
                raise AssertionError(f"Unexpected gog call: {args}")

            with (
                mock.patch.object(ai_mem_publish, "PUBLISHED_DIR", pub_dir),
                mock.patch.object(ai_mem_publish, "MANIFEST_JSON_PATH", manifest_path),
                mock.patch.object(ai_mem_publish, "build_gog_env", return_value={}),
                mock.patch.object(
                    ai_mem_publish,
                    "load_client_env",
                    return_value={
                        "SUPERMEMORY_BASE_URL": "http://127.0.0.1:6767",
                        "SUPERMEMORY_API_KEY": "k",
                        "SUPERMEMORY_CONTAINER_TAG": "t",
                    },
                ),
                mock.patch.object(ai_mem_publish, "verify_drive_folders", return_value={"published": {"id": "pub-folder"}}),
                mock.patch.object(ai_mem_publish, "enumerate_supermemory_docs", return_value=([doc], False, 1)),
                mock.patch.object(ai_mem_publish, "gog_drive_ls_all", return_value=live_entries),
                mock.patch.object(ai_mem_publish, "fetch_supermemory_profile", return_value={}),
                mock.patch.object(ai_mem_publish, "run_gog", side_effect=fake_run_gog) as gog_mock,
                mock.patch("sys.stdout", new_callable=io.StringIO) as out,
            ):
                rc = ai_mem_publish.run_publish()

            self.assertEqual(rc, 0)
            self.assertFalse((pub_dir / "stale-old.md").exists())
            self.assertTrue((pub_dir / "personal.md").is_file())
            self.assertTrue((pub_dir / "00-INDEX.md").is_file())
            self.assertTrue((pub_dir / "01-PROFILE.md").is_file())

            delete_calls = [c.args[0] for c in gog_mock.call_args_list if c.args[0][:2] == ["drive", "delete"]]
            self.assertEqual(delete_calls, [["drive", "delete", "id-stale-drive", "--force"]])
            saved_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(set(saved_manifest.keys()), {"00-INDEX.md", "01-PROFILE.md", "personal.md"})
            self.assertEqual(saved_manifest["personal.md"]["drive_file_id"], "id-personal")
            self.assertIn("skipped=1", out.getvalue())
            self.assertIn("pruned=1", out.getvalue())

            def failing_upload_gog(args, env=None, *, parse_json=True, timeout=120):
                if args[:2] == ["drive", "upload"]:
                    raise RuntimeError("upload boom")
                raise AssertionError(f"Unexpected gog call during upload failure: {args}")

            with (
                mock.patch.object(ai_mem_publish, "PUBLISHED_DIR", pub_dir),
                mock.patch.object(ai_mem_publish, "MANIFEST_JSON_PATH", manifest_path),
                mock.patch.object(ai_mem_publish, "build_gog_env", return_value={}),
                mock.patch.object(
                    ai_mem_publish,
                    "load_client_env",
                    return_value={
                        "SUPERMEMORY_BASE_URL": "http://127.0.0.1:6767",
                        "SUPERMEMORY_API_KEY": "k",
                        "SUPERMEMORY_CONTAINER_TAG": "t",
                    },
                ),
                mock.patch.object(ai_mem_publish, "verify_drive_folders", return_value={"published": {"id": "pub-folder"}}),
                mock.patch.object(ai_mem_publish, "enumerate_supermemory_docs", return_value=([doc], False, 1)),
                mock.patch.object(ai_mem_publish, "gog_drive_ls_all", return_value=live_entries),
                mock.patch.object(ai_mem_publish, "fetch_supermemory_profile", return_value={}),
                mock.patch.object(ai_mem_publish, "run_gog", side_effect=failing_upload_gog) as fail_gog_mock,
                mock.patch("sys.stdout", new_callable=io.StringIO),
            ):
                fail_rc = ai_mem_publish.run_publish()
            self.assertEqual(fail_rc, 1)
            self.assertFalse(
                any(c.args[0][:2] == ["drive", "delete"] for c in fail_gog_mock.call_args_list)
            )


class AiMemBackupTests(unittest.TestCase):
    def test_read_live_snapshot_buffers_fd_ownership_on_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            with (
                mock.patch.object(ai_mem_backup, "DATA_DIR", data_dir),
                mock.patch.object(os.path, "ismount", return_value=True),
                mock.patch.object(os, "open", return_value=42),
                mock.patch.object(os, "fstat", side_effect=OSError("stat failed")),
                mock.patch.object(os, "close") as close_mock,
            ):
                with self.assertRaises(OSError):
                    ai_mem_backup.read_live_snapshot_buffers()
                close_mock.assert_called_once_with(42)

            bad_fh = mock.MagicMock()
            bad_fh.__enter__.return_value = bad_fh
            bad_fh.__exit__.return_value = False
            bad_fh.read.side_effect = OSError("read failed")
            with (
                mock.patch.object(ai_mem_backup, "DATA_DIR", data_dir),
                mock.patch.object(os.path, "ismount", return_value=True),
                mock.patch.object(os, "open", return_value=43),
                mock.patch.object(os, "fstat", return_value=mock.Mock(st_mtime=1234)),
                mock.patch.object(os, "fdopen", return_value=bad_fh),
                mock.patch.object(os, "close") as close_after_fdopen,
            ):
                with self.assertRaises(OSError):
                    ai_mem_backup.read_live_snapshot_buffers()
                close_after_fdopen.assert_not_called()

    def test_cli_help_and_resolve_age_bin(self) -> None:
        out = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["ai-mem-backup-drive.py", "--help"]),
            contextlib.redirect_stdout(out),
            self.assertRaises(SystemExit) as ctx,
        ):
            ai_mem_backup.main()
        self.assertEqual(ctx.exception.code, 0)
        help_text = out.getvalue()
        self.assertIn("age-encrypted", help_text)
        self.assertIn(".tar.gz.age", help_text)
        self.assertNotIn("unencrypted", help_text)

        self.assertEqual(ai_mem_backup.resolve_age_bin("/custom/age"), "/custom/age")
        with mock.patch.dict(os.environ, {"AGE_BIN": "/env/age"}):
            self.assertEqual(ai_mem_backup.resolve_age_bin(), "/env/age")
        with (
            mock.patch.dict(os.environ, {"AGE_BIN": ""}),
            mock.patch.object(os.path, "exists", return_value=False),
            mock.patch.object(shutil, "which", return_value="/nix/store/age/bin/age"),
        ):
            self.assertEqual(ai_mem_backup.resolve_age_bin(), "/nix/store/age/bin/age")

    def test_prune_old_snapshots_keep_pinning_and_nonfatal_errors(self) -> None:
        entries = [
            {"id": "f-folder", "name": "supermemory-data-20260101T000000Z.tar.gz.age", "mimeType": ai_mem_backup.FOLDER_MIME_TYPE},
            {"id": "f-trashed", "name": "supermemory-data-20260102T000000Z.tar.gz.age", "trashed": True},
            {"id": "f-latest", "name": "_LATEST.json", "mimeType": "application/json"},
            {"id": "f-oldest", "name": "supermemory-data-20261201T000000Z.tar.gz"},
            {"id": "f-pinned", "name": "supermemory-data-20261202T000000Z.tar.gz.age"},
            {"id": "f-mid-fail", "name": "supermemory-data-20261203T000000Z.tar.gz.age"},
            {"id": "f-keep-2", "name": "supermemory-data-20261204T000000Z.tar.gz.age"},
            {"id": "f-keep-1", "name": "supermemory-data-20261205T000000Z.tar.gz.age"},
        ]
        deleted: list[str] = []

        def fake_run_gog(args, env=None, *, parse_json=False, timeout=60):
            fid = args[2]
            if fid == "f-mid-fail":
                raise RuntimeError("transient delete error")
            deleted.append(fid)
            return ""

        with (
            mock.patch.object(ai_mem_backup, "run_gog", side_effect=fake_run_gog),
            mock.patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            pruned = ai_mem_backup.prune_old_snapshots(entries, keep=2, preserve_id="f-pinned", env={})

        self.assertEqual(pruned, 1)
        self.assertEqual(deleted, ["f-oldest"])
        self.assertIn("WARN prune failed name=supermemory-data-20261203T000000Z.tar.gz.age id=f-mid-fail", err.getvalue())


class AiMemRepoSyncTests(unittest.TestCase):
    def test_is_excluded_rules(self) -> None:
        self.assertTrue(ai_mem_sync.is_excluded(Path("secrets/pi.yaml")))
        self.assertTrue(ai_mem_sync.is_excluded(Path(".git/HEAD")))
        self.assertTrue(ai_mem_sync.is_excluded(Path(".env")))
        self.assertTrue(ai_mem_sync.is_excluded(Path(".env.local")))
        self.assertTrue(ai_mem_sync.is_excluded(Path("foo/bar.pyc")))
        self.assertTrue(ai_mem_sync.is_excluded(Path("assets/img.png")))
        self.assertFalse(ai_mem_sync.is_excluded(Path("README.md")))
        self.assertFalse(ai_mem_sync.is_excluded(Path("modules/hermes.nix")))

    def test_scan_for_secrets_detects_synthetic_tokens_and_allows_clean_text(self) -> None:
        self.assertEqual(ai_mem_sync.scan_for_secrets("# Clean Markdown\nAll clear.\n"), [])

        # Construct synthetic patterns dynamically so repo secret scanners stay clean.
        synth_ghp = "ghp" + "_" + ("A1b2C3d4E5" * 3)
        synth_sk = "sk" + "-" + ("xYz9876543" * 3)
        synth_age = "AGE-SECRET-" + "KEY-" + ("ABCDEFGHIJ" * 3)
        synth_pem = "-----BEGIN OPENSSH " + "PRIVATE KEY-----"

        self.assertIn("github_classic_pat", ai_mem_sync.scan_for_secrets(synth_ghp))
        self.assertIn("openai_or_api_sk", ai_mem_sync.scan_for_secrets(synth_sk))
        self.assertIn("age_secret_key", ai_mem_sync.scan_for_secrets(synth_age))
        self.assertIn("private_key_block", ai_mem_sync.scan_for_secrets(synth_pem))

    def test_collect_text_files_raises_on_unreadable_root_or_file(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("chmod 0000 is bypassed when running as root")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "skills"
            root.mkdir(mode=0o700)
            os.chmod(root, 0o000)
            try:
                with self.assertRaises(PermissionError):
                    ai_mem_sync.collect_text_files(root)
            finally:
                os.chmod(root, 0o700)

            secret_skill = root / "skill.md"
            secret_skill.write_text("# skill\n", encoding="utf-8")
            os.chmod(secret_skill, 0o000)
            try:
                with self.assertRaises(PermissionError):
                    ai_mem_sync.collect_text_files(root)
            finally:
                os.chmod(secret_skill, 0o600)

    def test_is_excluded_blocks_dot_env_suffix_and_allows_env_py(self) -> None:
        self.assertTrue(ai_mem_sync.is_excluded(Path("foo.env")))
        self.assertTrue(ai_mem_sync.is_excluded(Path("config/prod.env")))
        self.assertTrue(ai_mem_sync.is_excluded(Path("prod.env.local")))
        self.assertFalse(ai_mem_sync.is_excluded(Path("env.py")))
        self.assertFalse(ai_mem_sync.is_excluded(Path("modules/environment.nix")))

    def test_scan_for_secrets_detects_telegram_google_and_tailscale_tokens(self) -> None:
        synth_tg = "123456789" + ":" + "AbCdEfGhIjKlMnOpQrStUvWxYz012345678"
        synth_gapi = "AIza" + "0123456789AbCdEfGhIjKlMnOpQrStUvWxY"
        synth_gsecret = "GOCSPX-" + "0123456789AbCdEfGhIjKl"
        synth_gtok = "ya29." + "0123456789AbCdEfGhIjKl"
        synth_ts_auth = "tskey" + "-auth-" + "0123456789ab"
        synth_ts_api = "tskey" + "-api-" + "0123456789ab"
        synth_ts_client = "tskey" + "-client-" + "0123456789ab"

        self.assertIn("telegram_bot_token", ai_mem_sync.scan_for_secrets(synth_tg))
        self.assertIn("google_api_key", ai_mem_sync.scan_for_secrets(synth_gapi))
        self.assertIn("google_oauth_client_secret", ai_mem_sync.scan_for_secrets(synth_gsecret))
        self.assertIn("google_oauth_access_token", ai_mem_sync.scan_for_secrets(synth_gtok))
        for ts_tok in (synth_ts_auth, synth_ts_api, synth_ts_client):
            self.assertIn("tailscale_key", ai_mem_sync.scan_for_secrets(ts_tok))

    def test_repo_sync_lock_manifest_and_drive_scoping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            lock_path = state_dir / "repo-sync-test.lock"
            with ai_mem_sync.repo_sync_lock(lock_path) as first:
                self.assertTrue(first)
                with ai_mem_sync.repo_sync_lock(lock_path) as second:
                    self.assertFalse(second)

            manifest = ai_mem_sync.write_manifest(state_dir, {"status": "ok", "count": 2})
            self.assertEqual(json.loads(manifest.read_text(encoding="utf-8")), {"status": "ok", "count": 2})

            snap_file = state_dir / "snap.md"
            snap_file.write_text("# snap\n", encoding="utf-8")
            with mock.patch.object(
                ai_mem_sync,
                "run_gog",
                side_effect=[
                    mock.Mock(stdout=json.dumps({"files": [{"id": "folder-1"}]})),
                    mock.Mock(stdout=json.dumps({"files": []})),
                    mock.Mock(stdout="{}"),
                ],
            ) as gog_mock:
                fid = ai_mem_sync.ensure_drive_folder("pi-nixos-mirror")
                self.assertEqual(fid, "folder-1")
                ai_mem_sync.upload_snapshot(fid, snap_file, filename="pi-nixos-snapshot.md")
            ls_query = gog_mock.call_args_list[0].args[0]
            self.assertIn("'root' in parents", " ".join(ls_query))
            upload_cmd = gog_mock.call_args_list[2].args[0]
            self.assertIn("--name", upload_cmd)
            self.assertIn("pi-nixos-snapshot.md", upload_cmd)


class AiMemCommonTests(unittest.TestCase):
    def test_gog_drive_ls_all_pagination_and_cycle_guard(self) -> None:
        pages = [
            {"files": [{"id": "f1"}], "nextPageToken": "tok2"},
            {"items": [{"id": "f2"}], "nextPageToken": "tok2"},
        ]
        with mock.patch.object(ai_mem_common, "run_gog", side_effect=pages) as gog_mock:
            entries = ai_mem_common.gog_drive_ls_all(
                parent_id="p1",
                query="trashed = false",
                extra_args=["--no-all-drives"],
                env={"GOG_KEYRING_PASSWORD": "pw"},
                max_per_page=50,
            )
        self.assertEqual(entries, [{"id": "f1"}, {"id": "f2"}])
        self.assertEqual(gog_mock.call_count, 2)
        first_cmd = gog_mock.call_args_list[0].args[0]
        self.assertIn("--parent", first_cmd)
        self.assertIn("--query", first_cmd)
        self.assertIn("--no-all-drives", first_cmd)
        self.assertEqual(gog_mock.call_args_list[1].args[0][-2:], ["--page", "tok2"])

        with mock.patch.object(ai_mem_common, "run_gog", return_value=None):
            self.assertEqual(ai_mem_common.gog_drive_ls_all(env={}), [])

    def test_load_client_env_parsing_and_error_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.env"
            with self.assertRaises(RuntimeError):
                ai_mem_common.load_client_env(missing)

            env_path = Path(tmp) / "client.env"
            env_path.write_text(
                "# comment\n"
                "\n"
                'SUPERMEMORY_BASE_URL="http://127.0.0.1:6767/"\n'
                "SUPERMEMORY_API_KEY='super-secret-value'\n"
                "SUPERMEMORY_CONTAINER_TAG=drive-ai-memory\n",
                encoding="utf-8",
            )
            cfg = ai_mem_common.load_client_env(env_path)
            self.assertEqual(cfg["SUPERMEMORY_BASE_URL"], "http://127.0.0.1:6767")
            self.assertEqual(cfg["SUPERMEMORY_API_KEY"], "super-secret-value")
            self.assertEqual(cfg["SUPERMEMORY_CONTAINER_TAG"], "drive-ai-memory")

            bad_env = Path(tmp) / "bad.env"
            bad_env.write_text("SUPERMEMORY_API_KEY=do-not-leak-me\n", encoding="utf-8")
            with self.assertRaises(RuntimeError) as ctx:
                ai_mem_common.load_client_env(bad_env)
            self.assertIn("SUPERMEMORY_BASE_URL", str(ctx.exception))
            self.assertIn("SUPERMEMORY_CONTAINER_TAG", str(ctx.exception))
            self.assertNotIn("do-not-leak-me", str(ctx.exception))

    def test_write_text_and_json_atomic_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            txt_path = root / "nested" / "note.txt"
            ai_mem_common.write_text_atomic(txt_path, "héllo\n")
            self.assertEqual(txt_path.read_text(encoding="utf-8"), "héllo\n")

            json_path = root / "nested" / "data.json"
            ai_mem_common.write_json_atomic(json_path, {"ok": True})
            self.assertEqual(json.loads(json_path.read_text(encoding="utf-8")), {"ok": True})
            self.assertEqual([p.name for p in json_path.parent.iterdir() if p.name.startswith(".")], [])

            with (
                mock.patch.object(ai_mem_common.os, "replace", side_effect=OSError("disk full")),
                self.assertRaises(OSError),
            ):
                ai_mem_common.write_text_atomic(txt_path, "fail")
            self.assertEqual([p.name for p in txt_path.parent.iterdir() if p.name.startswith(".")], [])

    def test_verify_drive_folders_drift_and_missing_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folders_path = Path(tmp) / "folders.json"
            folders_path.write_text(
                json.dumps(
                    {
                        "root": {"id": "root-cached", "name": "AI-Memory"},
                        "inbox": {"id": "in-stale", "name": "inbox"},
                        "processed": {"id": "proc-1", "name": "processed"},
                        "published": {"id": "pub-1", "name": "published"},
                    }
                ),
                encoding="utf-8",
            )
            root_payload = {
                "files": [
                    {"id": "root-other", "name": "AI-Memory", "mimeType": ai_mem_common.FOLDER_MIME_TYPE},
                    {"id": "root-cached", "name": "AI-Memory", "mimeType": ai_mem_common.FOLDER_MIME_TYPE},
                ]
            }
            children = [
                {"id": "in-live", "name": "inbox", "mimeType": ai_mem_common.FOLDER_MIME_TYPE},
                {"id": "proc-1", "name": "processed", "mimeType": ai_mem_common.FOLDER_MIME_TYPE},
                {"id": "pub-1", "name": "published", "mimeType": ai_mem_common.FOLDER_MIME_TYPE},
            ]
            with (
                mock.patch.object(ai_mem_common, "FOLDERS_JSON_PATH", folders_path),
                mock.patch.object(ai_mem_common, "run_gog", return_value=root_payload),
                mock.patch.object(ai_mem_common, "gog_drive_ls_all", return_value=children),
                mock.patch("sys.stdout", new_callable=io.StringIO) as out,
            ):
                verified = ai_mem_common.verify_drive_folders(env={})

            self.assertEqual(verified["root"]["id"], "root-cached")
            self.assertEqual(verified["inbox"]["id"], "in-live")
            self.assertIn("WARN folders.json drifted for inbox", out.getvalue())
            self.assertEqual(json.loads(folders_path.read_text(encoding="utf-8")), verified)

            with (
                mock.patch.object(ai_mem_common, "FOLDERS_JSON_PATH", folders_path),
                mock.patch.object(ai_mem_common, "run_gog", return_value=root_payload),
                mock.patch.object(ai_mem_common, "gog_drive_ls_all", return_value=children[:2]),
                self.assertRaises(RuntimeError),
            ):
                ai_mem_common.verify_drive_folders(env={})

    def test_sync_lock_exclusive_and_persistent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "state" / "sync.lock"
            with ai_mem_common.sync_lock(lock_path) as first:
                self.assertTrue(first)
                with ai_mem_common.sync_lock(lock_path) as second:
                    self.assertFalse(second)
            self.assertTrue(lock_path.exists())
            with ai_mem_common.sync_lock(lock_path) as third:
                self.assertTrue(third)


if __name__ == "__main__":
    unittest.main()
