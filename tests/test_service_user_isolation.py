"""Tests for ADR D-42 (Issue #6): service-user isolation off carlo."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MEMORY_NIX = REPO_ROOT / "modules" / "memory.nix"
COMMS_NIX = REPO_ROOT / "modules" / "comms.nix"
HERMES_NIX = REPO_ROOT / "modules" / "hermes.nix"
WATCHDOGS_NIX = REPO_ROOT / "modules" / "watchdogs.nix"
DECISIONS_MD = REPO_ROOT / "docs" / "DECISIONS.md"


class ServiceUserIsolationTests(unittest.TestCase):
    """Verify modules/memory.nix and modules/comms.nix isolate services off carlo."""

    def test_memory_module_has_zero_carlo_services(self) -> None:
        text = MEMORY_NIX.read_text(encoding="utf-8")
        self.assertNotIn('User = "carlo"', text)
        self.assertIn("users.users.aimem =", text)
        self.assertIn('owner = "aimem";', text)
        self.assertIn("ProtectHome = true;", text)

    def test_comms_module_isolates_services_with_single_bridge_exception(self) -> None:
        text = COMMS_NIX.read_text(encoding="utf-8")
        carlo_users = re.findall(r'User\s*=\s*"carlo"', text)
        self.assertEqual(
            len(carlo_users),
            1,
            "Only hermes-shared-sync may run as User = carlo in modules/comms.nix",
        )
        self.assertIn("users.users.comms =", text)
        self.assertIn("users.users.jobsearch =", text)
        self.assertIn("ProtectHome = true;", text)

    def test_d06_and_d12_invariants_preserved(self) -> None:
        comms_raw = COMMS_NIX.read_text(encoding="utf-8")
        comms = "\n".join(line for line in comms_raw.splitlines() if not line.strip().startswith("#"))
        hermes_raw = HERMES_NIX.read_text(encoding="utf-8")
        hermes = "\n".join(line for line in hermes_raw.splitlines() if not line.strip().startswith("#"))
        memory = MEMORY_NIX.read_text(encoding="utf-8")

        self.assertIn("WHATSAPP_READ_ONLY=1", comms)
        self.assertIn("ARM_READ_ONLY_GUARD=1", comms)
        self.assertNotIn("GMAIL_MODE=send", comms)
        self.assertIn('"GMAIL_MODE=draft-only"', hermes)
        self.assertNotIn('"GMAIL_MODE=send"', hermes)
        self.assertIn("BindReadOnlyPaths", memory)
        self.assertIn("supermemory_legacy_machine_id", memory)
        self.assertIn("programs.nix-ld.enable = true;", memory)

        # modules/comms.nix no longer declares digest-board (it only mentions GMAIL_MODE=draft-only in a legacy comment);
        # digest-board's real GMAIL_MODE=draft-only environment is enforced via composed nix eval in test_nix_eval_invariants.py.
        nix_eval_tests = (REPO_ROOT / "tests" / "test_nix_eval_invariants.py").read_text(encoding="utf-8")
        self.assertIn('"GMAIL_MODE=draft-only"', nix_eval_tests)
        self.assertIn('"GMAIL_MODE=send"', nix_eval_tests)

    def test_watchdogs_tracks_migrated_paths(self) -> None:
        watchdogs = WATCHDOGS_NIX.read_text(encoding="utf-8")
        self.assertIn("/var/lib/comms/whatsapp-spike/listen.mjs", watchdogs)
        self.assertNotIn("/var/lib/comms/digest-board/server.py", watchdogs)
        self.assertIn("photoprism digest-board jobsearch-serve", watchdogs)
        self.assertNotIn("/var/lib/jobsearch/jobsearch/jobsearch/serve.py", watchdogs)
        self.assertIn(
            "/var/lib/ai-memory/.local/ai-memory/.state/skills-mutable-manifest.json",
            watchdogs,
        )
        self.assertIn(
            "/var/lib/ai-memory/.local/ai-memory/.state/pi-nixos-mirror-manifest.json",
            watchdogs,
        )

    def test_decisions_documents_d42(self) -> None:
        decisions = DECISIONS_MD.read_text(encoding="utf-8")
        self.assertIn("| **D-42** |", decisions)


if __name__ == "__main__":
    unittest.main()
