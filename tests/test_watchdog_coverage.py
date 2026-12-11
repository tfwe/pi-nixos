"""Watchdog coverage-gap and Supermemory hardening assertions (ADR D-69, D-70).

Verifies that ``modules/watchdogs.nix`` closes the four ``hermes-watchdog``
coverage gaps (recurring timer liveness, HTTP health probes, disk headroom,
and a loud ``watchdog-alert`` credential fallback), enforces D-70 Supermemory
HTTP liveness, ``systemd-oomd`` anti-thrash settings, and host-manifest
accuracy, and verifies ``ARCHITECTURE.md`` records D-69 and D-70. Runs cleanly
under both ``pytest`` and ``python3 -m unittest discover``.
"""

from __future__ import annotations

import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

WATCHDOGS = (REPO_ROOT / "modules" / "watchdogs.nix").read_text(encoding="utf-8")
ARCHITECTURE = (REPO_ROOT / "ARCHITECTURE.md").read_text(encoding="utf-8")
MEMORY = (REPO_ROOT / "modules" / "memory.nix").read_text(encoding="utf-8")
HOST_CONFIG = (REPO_ROOT / "hosts" / "pi" / "configuration.nix").read_text(encoding="utf-8")
HERMES = (REPO_ROOT / "modules" / "hermes.nix").read_text(encoding="utf-8")

# watchdog-alert script body: from the writeShellScriptBin opening to the
# end of the surrounding let-block.
_ALERT_BODY = WATCHDOGS.split(
    'watchdogAlert = pkgs.writeShellScriptBin "watchdog-alert" ', 1
)[1].split("\nin\n", 1)[0]

# The five HTTP probe targets asserted in the hermes-watchdog script.
# Tailnet probes interpolate the SOPS-rendered PI_TAILSCALE_IP variable.
HTTP_ENDPOINTS = (
    "http://127.0.0.1:6767/",
    "http://''${PI_TAILSCALE_IP}:9119/",
    "http://''${PI_TAILSCALE_IP}:2342/",
    "http://''${PI_TAILSCALE_IP}:9130/",
    "http://''${PI_TAILSCALE_IP}:8770/",
)

# (timer, max age in seconds) = 2x repo interval + margin.
TIMERS = (
    ("ai-mem-ingest", 900),
    ("pi-nixos-drive-sync", 4200),
    ("ai-mem-publish", 7800),
    ("api-spend-breaker", 7800),
    ("resume-drive-sync", 45000),
    ("supermemory-backup", 45000),
    ("hermes-state-snapshot", 45000),
    ("skills-mutable-drive-sync", 45000),
    ("hermes-trace-eval", 176400),
)


class WatchdogAlertTests(unittest.TestCase):
    def test_missing_credentials_exit_nonzero(self):
        self.assertIn("exit 1", _ALERT_BODY)
        self.assertNotIn("exit 0", _ALERT_BODY)

    def test_missing_credentials_log_to_stderr_and_wall(self):
        self.assertIn("cannot notify Telegram for $FAILED_UNIT", _ALERT_BODY)
        self.assertIn(">&2", _ALERT_BODY)
        self.assertIn("${pkgs.util-linux}/bin/wall", _ALERT_BODY)

    def test_chat_id_read_is_guarded_by_readability_check(self):
        self.assertIn(
            'if [ -r "${config.sops.secrets.telegram_chat_id.path}" ]; then',
            _ALERT_BODY,
        )


class WatchdogHttpProbeTests(unittest.TestCase):
    def test_probes_all_five_endpoints(self):
        self.assertIn("check_http_health", WATCHDOGS)
        for endpoint in HTTP_ENDPOINTS:
            self.assertIn(endpoint, WATCHDOGS)

    def test_reads_tailscale_ip_from_sops_secret(self):
        self.assertIn("${config.sops.secrets.pi_tailscale_ip.path}", WATCHDOGS)

    def test_fails_on_unreachable_or_server_error(self):
        self.assertIn('[ "$code" = "000" ] || [ "$code" -ge 500 ]', WATCHDOGS)


class WatchdogTimerLivenessTests(unittest.TestCase):
    def test_checks_all_nine_timers_with_margins(self):
        for name, max_age in TIMERS:
            self.assertIn(f'check_timer_liveness "{name}" {max_age}', WATCHDOGS)

    def test_uses_last_trigger_and_active_enter(self):
        self.assertIn("LastTriggerUSec", WATCHDOGS)
        self.assertIn("ActiveEnterTimestamp", WATCHDOGS)

    def test_skips_unloaded_units(self):
        self.assertIn('[ "$load_state" != "loaded" ]; then', WATCHDOGS)
        self.assertIn("return 0", WATCHDOGS)


class WatchdogDiskHeadroomTests(unittest.TestCase):
    def test_checks_root_and_ssd_via_df(self):
        self.assertIn('check_disk_headroom "/"', WATCHDOGS)
        self.assertIn('check_disk_headroom "/mnt/ssd"', WATCHDOGS)
        self.assertIn("df -P", WATCHDOGS)

    def test_fails_above_ninety_percent(self):
        self.assertIn('[ "$pct" -gt 90 ]', WATCHDOGS)


class SupermemoryHardeningD70Tests(unittest.TestCase):
    def test_strict_supermemory_http_liveness_probe(self):
        self.assertIn("curl -fsS -m 5 -o /dev/null http://127.0.0.1:6767/", WATCHDOGS)
        self.assertIn(
            "WATCHDOG FAIL: supermemory HTTP liveness check failed on 127.0.0.1:6767",
            WATCHDOGS,
        )
        self.assertNotIn('check_http_health "supermemory"', WATCHDOGS)

    def test_supermemory_oomd_anti_thrash_guard(self):
        for expected in (
            'ManagedOOMMemoryPressure = "kill";',
            'ManagedOOMMemoryPressureLimit = "75%";',
            'OOMPolicy = "stop";',
            'MemoryHigh = "1200M";',
            'MemoryMax = "1600M";',
            'MemorySwapMax = "1G";',
        ):
            self.assertIn(expected, MEMORY)
        for expected in (
            "systemd.oomd = {",
            "enable = true;",
            "enableSystemSlice = true;",
        ):
            self.assertIn(expected, HOST_CONFIG)

    def test_host_manifest_supermemory_wording(self):
        self.assertIn("unit: `supermemory.service`", HERMES)
        self.assertIn("container-tag: `drive-ai-memory`", HERMES)
        self.assertNotIn("(container: `drive-ai-memory`)", HERMES)


class ArchitectureAdrTests(unittest.TestCase):
    def test_d69_row_present(self):
        self.assertIn("| **D-69** |", ARCHITECTURE)

    def test_d70_row_present(self):
        self.assertIn("| **D-70** |", ARCHITECTURE)


if __name__ == "__main__":
    unittest.main()
