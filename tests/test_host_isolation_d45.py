"""Unit tests for ADR D-45 (Issue #17): host isolation, PhotoPrism tailnet bind, and age backup encryption."""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
AI_MEM_DIR = REPO_ROOT / "modules" / "ai-mem"
if str(AI_MEM_DIR) not in sys.path:
    sys.path.insert(0, str(AI_MEM_DIR))


def _load_backup_module():
    spec = importlib.util.spec_from_file_location(
        "ai_mem_backup_drive", AI_MEM_DIR / "ai-mem-backup-drive.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestHostIsolationD45(unittest.TestCase):
    def test_hermes_group_narrowed_and_acls_declared(self) -> None:
        hermes = (REPO_ROOT / "modules" / "hermes.nix").read_text(encoding="utf-8")
        comms = (REPO_ROOT / "modules" / "comms.nix").read_text(encoding="utf-8")
        memory = (REPO_ROOT / "modules" / "memory.nix").read_text(encoding="utf-8")

        self.assertIn("users.groups.hermes-shared = {};", hermes)
        self.assertIn("u:aimem:--x,u:comms:--x", hermes)
        self.assertIn("A+ /var/lib/hermes/skills-mutable", hermes)
        self.assertIn("A+ /var/lib/hermes/scripts", hermes)
        self.assertIn("a+ /var/lib/hermes/state - - - - u:comms:rwx", hermes)
        self.assertIn("A+ /var/lib/hermes/skills/productivity", hermes)
        self.assertIn("chmod o-rwx", hermes)

        self.assertNotIn('extraGroups = [ "hermes" ];', comms)
        self.assertNotIn('extraGroups = [ "hermes" ];', memory)
        self.assertIn('Group = "hermes-shared";', comms)
        self.assertNotIn('ReadWritePaths = [ "/var/lib/comms/digest-board" "/var/lib/hermes" ];', comms)

    def test_photoprism_tailnet_bind_and_security_sudo_doc(self) -> None:
        comms = (REPO_ROOT / "modules" / "comms.nix").read_text(encoding="utf-8")
        sec = (REPO_ROOT / "SECURITY.md").read_text(encoding="utf-8")
        decisions = (REPO_ROOT / "docs" / "DECISIONS.md").read_text(encoding="utf-8")

        self.assertNotIn('address = "0.0.0.0";', comms)
        self.assertIn('sops.templates."photoprism.env"', comms)
        self.assertIn("environment.PHOTOPRISM_HTTP_HOST = lib.mkForce null;", comms)
        self.assertIn('"tailscaled.service"', comms)
        self.assertIn("security.sudo.wheelNeedsPassword = false", sec)
        self.assertIn("| **D-45** |", decisions)

    def test_backup_loads_age_recipients_from_sops_yaml(self) -> None:
        mod = _load_backup_module()
        with mock.patch.dict(
            os.environ,
            {
                "SUPERMEMORY_BACKUP_SOPS_YAML": str(REPO_ROOT / ".sops.yaml"),
                "SUPERMEMORY_BACKUP_AGE_RECIPIENTS": "",
            },
            clear=False,
        ):
            recipients = mod.load_age_recipients()
        self.assertGreaterEqual(len(recipients), 2)
        for r in recipients:
            self.assertTrue(r.startswith("age1"))

    def test_backup_encrypt_archive_age_and_archive_regex(self) -> None:
        mod = _load_backup_module()
        self.assertIsNotNone(mod.ARCHIVE_RE.match("supermemory-data-20261209T184752Z.tar.gz.age"))
        self.assertIsNotNone(mod.ARCHIVE_RE.match("supermemory-data-20261209T184752Z.tar.gz"))

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "plain.tar.gz"
            dst = Path(td) / "plain.tar.gz.age"
            src.write_bytes(b"dummy-tar-gz")

            def fake_run(cmd, **kwargs):
                out_idx = cmd.index("-o") + 1
                Path(cmd[out_idx]).write_bytes(b"age-encryption.org/v1\nFAKECIPHERTEXT")
                return mock.Mock(returncode=0, stderr="")

            with mock.patch.object(mod.subprocess, "run", side_effect=fake_run) as m_run:
                sha, size = mod.encrypt_archive_age(
                    src, dst, ["age1aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]
                )
            self.assertEqual(len(sha), 64)
            self.assertGreater(size, 20)
            called_cmd = m_run.call_args[0][0]
            self.assertIn("-e", called_cmd)
            self.assertIn("-r", called_cmd)


if __name__ == "__main__":
    unittest.main()
