"""Unit tests for modules/ai-mem scripts (stdlib unittest, pytest-compatible)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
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
ai_mem_sync = _load_module("ai_mem_repo_sync_under_test", "ai-mem-repo-sync-drive.py")


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> "_FakeHTTPResponse":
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


if __name__ == "__main__":
    unittest.main()
