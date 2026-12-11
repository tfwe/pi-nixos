"""Unit tests enforcing ADR D-43 (Issue #7) network, firewall, and storage hardening."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_NIX = REPO_ROOT / "hosts" / "pi" / "configuration.nix"
COMMS_NIX = REPO_ROOT / "modules" / "comms.nix"
HERMES_NIX = REPO_ROOT / "modules" / "hermes.nix"
DECISIONS_MD = REPO_ROOT / "docs" / "DECISIONS.md"


def _strip_nix_comments(text: str) -> str:
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


class NetworkAndStorageHardeningTests(unittest.TestCase):
    """Static regression checks for Issue #7 / ADR D-43 invariants."""

    def test_tailscale0_uses_explicit_ports_and_nodivert(self) -> None:
        code = _strip_nix_comments(CONFIG_NIX.read_text(encoding="utf-8"))
        self.assertNotIn('trustedInterfaces = [ "tailscale0" ]', code)
        self.assertIn("interfaces.tailscale0", code)
        for port in ("445", "2342", "8770", "9119", "9130"):
            self.assertRegex(
                code,
                rf"interfaces\.tailscale0\s*=\s*\{{[^}}]*\b{port}\b",
                f"Expected port {port} in interfaces.tailscale0.allowedTCPPorts",
            )
        self.assertIn("--netfilter-mode=nodivert", code)

    def test_samba_invariants_preserved(self) -> None:
        code = _strip_nix_comments(CONFIG_NIX.read_text(encoding="utf-8"))
        self.assertIn("openFirewall = false;", code)
        self.assertNotIn("bind interfaces only", code)

    def test_jobsearch_and_hermes_dashboard_do_not_bind_all_interfaces(self) -> None:
        comms = _strip_nix_comments(COMMS_NIX.read_text(encoding="utf-8"))
        hermes = _strip_nix_comments(HERMES_NIX.read_text(encoding="utf-8"))

        self.assertNotIn("jobsearch.serve --host 0.0.0.0", comms)
        self.assertIn('sops.templates."jobsearch-serve.env"', comms)
        self.assertIn("JOBSEARCH_HOST", comms)

        self.assertNotIn("hermes dashboard --host 0.0.0.0", hermes)
        self.assertIn('sops.templates."hermes-dashboard.env"', hermes)
        self.assertIn("HERMES_DASHBOARD_HOST", hermes)

    def test_photoprism_static_user_and_zero_0777_tmpfiles(self) -> None:
        comms = _strip_nix_comments(COMMS_NIX.read_text(encoding="utf-8"))
        self.assertIn("users.users.photoprism", comms)
        self.assertIn("DynamicUser = lib.mkForce false;", comms)
        self.assertIn("d /mnt/ssd/photoprism-storage 0770 photoprism photoprism -", comms)

        nix_files = [CONFIG_NIX, *sorted((REPO_ROOT / "modules").glob("*.nix"))]
        for nix_path in nix_files:
            content = _strip_nix_comments(nix_path.read_text(encoding="utf-8"))
            self.assertIsNone(
                re.search(r"\b0?777\b", content),
                f"World-writable 0777 rule found in {nix_path.relative_to(REPO_ROOT)}",
            )

    def test_adr_d43_recorded(self) -> None:
        decisions = DECISIONS_MD.read_text(encoding="utf-8")
        self.assertIn("| **D-43** |", decisions)


if __name__ == "__main__":
    unittest.main()
