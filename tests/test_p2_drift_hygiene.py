"""Unit tests for ADR D-46 (Issue #18): digest-board port alignment, flake hygiene, opt-in post-commit, and provenance docs."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_verify_pi_ui():
    spec = importlib.util.spec_from_file_location(
        "verify_pi_ui_d46", REPO_ROOT / "scripts" / "verify-pi-ui.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestP2DriftAndHygieneD46(unittest.TestCase):
    def test_digest_board_port_aligned_with_firewall(self) -> None:
        mod = _load_verify_pi_ui()
        self.assertEqual(mod.APP_SPEC_MAP["digest-board"].default_port, 9130)

        cfg = (REPO_ROOT / "hosts" / "pi" / "configuration.nix").read_text(encoding="utf-8")
        m = re.search(
            r"interfaces\.tailscale0\s*=\s*\{[^}]*allowedTCPPorts\s*=\s*\[(.*?)\];",
            cfg,
            re.DOTALL,
        )
        self.assertIsNotNone(m, "tailscale0 allowedTCPPorts block missing in hosts/pi/configuration.nix")
        assert m is not None
        stripped = re.sub(r"#.*", "", m.group(1))
        allowed_ports = {int(p) for p in re.findall(r"\b(\d+)\b", stripped)}

        for app in mod.APP_SPECS:
            self.assertIn(
                app.default_port,
                allowed_ports,
                f"{app.name} default_port={app.default_port} missing from tailscale0 allowedTCPPorts={allowed_ports}",
            )

        ui_src = (REPO_ROOT / "scripts" / "verify-pi-ui.py").read_text(encoding="utf-8")
        self.assertNotIn("8765", ui_src)

    def test_nixos_hardware_dropped_from_flake_and_lock(self) -> None:
        flake_src = (REPO_ROOT / "flake.nix").read_text(encoding="utf-8")
        self.assertNotIn("nixos-hardware", flake_src)

        lock_data = json.loads((REPO_ROOT / "flake.lock").read_text(encoding="utf-8"))
        self.assertNotIn("nixos-hardware", lock_data.get("nodes", {}))
        root_inputs = lock_data["nodes"][lock_data["root"]].get("inputs", {})
        self.assertNotIn("nixos-hardware", root_inputs)

        cfg = (REPO_ROOT / "hosts" / "pi" / "configuration.nix").read_text(encoding="utf-8")
        self.assertIn("generic-extlinux-compatible.enable = true;", cfg)

    def test_post_commit_hook_is_opt_in(self) -> None:
        hook_path = REPO_ROOT / ".githooks" / "post-commit"
        hook_src = hook_path.read_text(encoding="utf-8")
        self.assertIn("hooks.autoPush", hook_src)
        self.assertIn("AUTO_PUSH", hook_src)
        self.assertIn("SKIP_AUTO_PUSH", hook_src)

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-b", "feat/test"], cwd=repo, check=True, capture_output=True)  # noqa: S603,S607
            env = {k: v for k, v in os.environ.items() if k not in ("AUTO_PUSH", "SKIP_AUTO_PUSH")}
            # Default run without hooks.autoPush or AUTO_PUSH=1 must exit 0 without attempting git push
            proc = subprocess.run(  # noqa: S603
                ["/usr/bin/env", "bash", str(hook_path)],
                cwd=repo,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"opt-in post-commit failed by default: {proc.stderr}")
            self.assertEqual(proc.stdout.strip(), "")

            # Even when opted in with AUTO_PUSH=1, exit 0 cleanly if no 'origin' remote exists
            opt_in_env = {**env, "AUTO_PUSH": "1"}
            proc_no_remote = subprocess.run(  # noqa: S603
                ["/usr/bin/env", "bash", str(hook_path)],
                cwd=repo,
                env=opt_in_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                proc_no_remote.returncode,
                0,
                f"post-commit failed when origin remote is absent: {proc_no_remote.stderr}",
            )
            self.assertEqual(proc_no_remote.stdout.strip(), "")

    def test_provenance_and_d46_documented(self) -> None:
        contrib = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
        arch = (REPO_ROOT / "ARCHITECTURE.md").read_text(encoding="utf-8")
        decisions = (REPO_ROOT / "docs" / "DECISIONS.md").read_text(encoding="utf-8")

        self.assertIn("## Repository Provenance & Issue Numbering", contrib)
        self.assertIn("#89", contrib)
        self.assertIn("#100", contrib)
        self.assertIn("#107", contrib)
        self.assertIn("hooks.autoPush", contrib)

        self.assertIn("| **D-46** |", decisions)
        self.assertNotIn("private GitHub repo (pi-nixos)", arch)


if __name__ == "__main__":
    unittest.main()
