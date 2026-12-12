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


if __name__ == "__main__":
    unittest.main()
