"""DR backup/restore round-trip and CI build-instantiation verification (ADR D-47, Issue #11)."""

from __future__ import annotations

import importlib.util
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
AI_MEM_DIR = REPO_ROOT / "modules" / "ai-mem"
if str(AI_MEM_DIR) not in sys.path:
    sys.path.insert(0, str(AI_MEM_DIR))


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load module {name} from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestDrAndBuildVerificationD47(unittest.TestCase):
    def test_ci_verifies_pi_system_derivation_instantiation(self) -> None:
        ci_yml = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn(
            "nix eval --raw .#nixosConfigurations.pi.config.system.build.toplevel.drvPath",
            ci_yml,
        )

    def test_triage_doc_and_adr_d47_present(self) -> None:
        triage = (REPO_ROOT / "tests" / "baselines" / "TRIAGE.md").read_text(encoding="utf-8")
        decisions = (REPO_ROOT / "docs" / "DECISIONS.md").read_text(encoding="utf-8")
        self.assertIn("qwen4-35b-a3b-gsq-rco-iq3_xxs.json", triage)
        self.assertIn("| **D-47** |", decisions)

    def test_review_diff_smoke_skips_cleanly_outside_git_repo(self) -> None:
        rd_mod = _load_module("test_review_diff_nongit_check", REPO_ROOT / "tests" / "test_review_diff.py")
        with (
            tempfile.TemporaryDirectory() as non_git_dir,
            mock.patch.object(rd_mod, "REPO_ROOT", Path(non_git_dir)),
        ):
            case = rd_mod.ReviewDiffTests("test_smoke_on_live_repo_head")
            with self.assertRaises(unittest.SkipTest):
                case.test_smoke_on_live_repo_head()

    def test_backup_restore_age_roundtrip_integrity(self) -> None:
        age_bin = shutil.which("age")
        keygen_bin = shutil.which("age-keygen")
        if not age_bin or not keygen_bin:
            self.skipTest("age/age-keygen not on PATH (run inside nix develop)")

        backup_mod = _load_module("ai_mem_backup_drive_dr", AI_MEM_DIR / "ai-mem-backup-drive.py")

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            src_dir = tmp / "supermemory-data"
            src_dir.mkdir()
            db_path = src_dir / "memory.db"

            conn = sqlite3.connect(db_path)
            try:
                conn.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
                conn.execute("INSERT INTO memories (body) VALUES (?)", ("dr-roundtrip-sentinel-d47",))
                conn.commit()
            finally:
                conn.close()

            plain_tar = tmp / "supermemory-data-20261209T220000Z.tar.gz"
            with tarfile.open(plain_tar, "w:gz") as tf:
                tf.add(db_path, arcname="memory.db")

            key_file = tmp / "dr-identity.key"
            gen = subprocess.run(  # noqa: S603  # fixed resolved binary, list args, shell=False
                [keygen_bin, "-o", str(key_file)],
                capture_output=True,
                text=True,
                check=True,
            )
            combined_out = "\n".join([gen.stdout, gen.stderr])
            pub_lines = [
                line.split(":", 1)[1].strip()
                for line in combined_out.splitlines()
                if "public key:" in line
            ]
            if not pub_lines:
                pub_lines = [
                    line.split(":", 1)[1].strip()
                    for line in key_file.read_text(encoding="utf-8").splitlines()
                    if "public key:" in line
                ]
            self.assertEqual(len(pub_lines), 1, "age-keygen did not emit a public key")
            recipient = pub_lines[0]
            self.assertTrue(recipient.startswith("age1"))

            enc_tar = tmp / "supermemory-data-20261209T220000Z.tar.gz.age"
            sha, size = backup_mod.encrypt_archive_age(plain_tar, enc_tar, [recipient], age_bin=age_bin)
            self.assertEqual(len(sha), 64)
            self.assertGreater(size, 0)
            self.assertTrue(enc_tar.read_bytes().startswith(b"age-encryption.org/v1"))

            dec_tar = tmp / "restored.tar.gz"
            subprocess.run(  # noqa: S603  # fixed resolved binary, list args, shell=False
                [age_bin, "-d", "-i", str(key_file), "-o", str(dec_tar), str(enc_tar)],
                capture_output=True,
                text=True,
                check=True,
            )

            restore_dir = tmp / "restored"
            restore_dir.mkdir()
            with tarfile.open(dec_tar, "r:gz") as tf:
                tf.extractall(restore_dir, filter="data")

            restored_db = restore_dir / "memory.db"
            self.assertTrue(restored_db.is_file())
            rconn = sqlite3.connect(restored_db)
            try:
                integrity = rconn.execute("PRAGMA integrity_check").fetchone()
                self.assertEqual(integrity, ("ok",))
                rows = rconn.execute("SELECT body FROM memories").fetchall()
                self.assertEqual(rows, [("dr-roundtrip-sentinel-d47",)])
            finally:
                rconn.close()


if __name__ == "__main__":
    unittest.main()
