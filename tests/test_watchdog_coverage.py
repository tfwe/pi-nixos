"""Watchdog coverage-gap and Supermemory hardening assertions (ADR D-69, D-70).

Verifies that ``modules/watchdogs.nix`` closes the four ``hermes-watchdog``
coverage gaps (recurring timer liveness, HTTP health probes, disk headroom,
and a loud ``watchdog-alert`` credential fallback), enforces D-70 Supermemory
HTTP liveness, ``systemd-oomd`` anti-thrash settings, and host-manifest
accuracy, and verifies ``docs/DECISIONS.md`` records D-69 and D-70. Runs cleanly
under both ``pytest`` and ``python3 -m unittest discover``.
"""

from __future__ import annotations

import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

WATCHDOGS = (REPO_ROOT / "modules" / "watchdogs.nix").read_text(encoding="utf-8")
DECISIONS = (REPO_ROOT / "docs" / "DECISIONS.md").read_text(encoding="utf-8")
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
    ("ai-mem-ingest", 2400),
    ("pi-nixos-drive-sync", 4200),
    ("ai-mem-publish", 7800),
    ("api-spend-breaker", 7800),
    ("resume-drive-sync", 45000),
    ("supermemory-backup", 45000),
    ("hermes-state-snapshot", 45000),
    ("skills-mutable-drive-sync", 45000),
    ("hermes-trace-eval", 176400),
    ("staged-coder-watcher", 600),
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


class DecisionsAdrTests(unittest.TestCase):
    def test_d69_row_present(self):
        self.assertIn("| **D-69** |", DECISIONS)

    def test_d70_row_present(self):
        self.assertIn("| **D-70** |", DECISIONS)


def _unescape_nix_shell(snippet: str) -> str:
    """Convert Nix indented shell string into runnable bash with PATH-resolved tools."""
    out = snippet.replace("''${", "${")
    return re.sub(r"\$\{pkgs\.[^}]+\}/bin/", "", out)


def _extract_watchdog_alert_script(chat_id_sops_path: Path) -> str:
    raw = _ALERT_BODY.strip()
    if raw.startswith("''"):
        raw = raw[2:]
    if raw.endswith(";"):
        raw = raw[:-1]
    if raw.rstrip().endswith("''"):
        raw = raw.rstrip()[:-2]
    script = _unescape_nix_shell(raw)
    return script.replace("${config.sops.secrets.telegram_chat_id.path}", str(chat_id_sops_path))


def _extract_hermes_watchdog_fn(fn_name: str) -> str:
    pattern = re.compile(rf"^[ \t]*({re.escape(fn_name)}\(\) \{{.*?^[ \t]*\}})", re.MULTILINE | re.DOTALL)
    match = pattern.search(WATCHDOGS)
    if match is None:
        raise AssertionError(f"Function {fn_name} not found in modules/watchdogs.nix")
    return _unescape_nix_shell(match.group(1))


class WatchdogBehavioralTests(unittest.TestCase):
    """Hermetic stubbed-PATH behavioral tests for modules/watchdogs.nix shell functions."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.stub_bin = self.tmp_dir / "bin"
        self.stub_bin.mkdir(parents=True)
        self.bash_bin = shutil.which("bash") or "/bin/bash"
        self.base_env = {"PATH": f"{self.stub_bin}:/usr/bin:/bin", "LC_ALL": "C"}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_stub(self, name: str, body: str) -> Path:
        path = self.stub_bin / name
        path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body + "\n", encoding="utf-8", newline="\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return path

    def _run_bash(self, script: str, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = dict(self.base_env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(  # noqa: S603
            [self.bash_bin, "-euo", "pipefail", "-c", script, "watchdog-test", *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_watchdog_alert_missing_credentials_and_valid_notification(self) -> None:
        wall_log = self.tmp_dir / "wall.log"
        curl_log = self.tmp_dir / "curl.log"
        sops_chat = self.tmp_dir / "sops_chat_id"
        self._write_stub("wall", f'printf "%s\n" "$*" >> "{wall_log}"')
        self._write_stub("uname", 'echo "pi-test"')
        self._write_stub("journalctl", 'echo "Dec 12 boom line"')
        self._write_stub(
            "curl",
            f'{{\n  cat\n  printf "ARGS:%s\n" "$*"\n}} > "{curl_log}"',
        )

        alert_script = _extract_watchdog_alert_script(sops_chat)

        res_missing = self._run_bash(alert_script, "supermemory.service")
        self.assertEqual(res_missing.returncode, 1)
        self.assertIn("cannot notify Telegram for supermemory.service", res_missing.stderr)
        self.assertIn("supermemory.service failed", wall_log.read_text(encoding="utf-8"))

        creds_dir = self.tmp_dir / "creds"
        creds_dir.mkdir()
        (creds_dir / "telegram_chat_id").write_text(" 998877 \n", encoding="utf-8")
        res_creds = self._run_bash(
            alert_script,
            "hermes-gateway.service",
            extra_env={"TELEGRAM_BOT_TOKEN": "bot-tok-123", "CREDENTIALS_DIRECTORY": str(creds_dir)},
        )
        self.assertEqual(res_creds.returncode, 0, res_creds.stderr)
        curl_out = curl_log.read_text(encoding="utf-8")
        self.assertIn("https://api.telegram.org/botbot-tok-123/sendMessage", curl_out)
        self.assertIn("chat_id=998877", curl_out)
        self.assertIn("hermes-gateway.service failed", curl_out)
        self.assertIn("Dec 12 boom line", curl_out)

        sops_chat.write_text("554433\n", encoding="utf-8")
        res_sops = self._run_bash(
            alert_script,
            "digest-board.service",
            extra_env={"TELEGRAM_BOT_TOKEN": "bot-tok-456"},
        )
        self.assertEqual(res_sops.returncode, 0, res_sops.stderr)
        self.assertIn("chat_id=554433", curl_log.read_text(encoding="utf-8"))

    def test_check_http_health_codes_and_failures(self) -> None:
        fn_src = _extract_hermes_watchdog_fn("check_http_health")
        self._write_stub(
            "curl",
            'url="${*: -1}"\n'
            'case "$url" in\n'
            '  *ok200*) printf "200" ;;\n'
            '  *auth401*) printf "401" ;;\n'
            '  *err502*) printf "502" ;;\n'
            '  *down*) exit 7 ;;\n'
            'esac',
        )

        for label, url, expected_rc in (
            ("ok", "http://example.invalid/ok200", 0),
            ("auth", "http://example.invalid/auth401", 0),
            ("bad_gw", "http://example.invalid/err502", 1),
            ("conn_refused", "http://example.invalid/down", 1),
        ):
            script = f'FAILED=0\n{fn_src}\ncheck_http_health "{label}" "{url}"\nexit "$FAILED"'
            res = self._run_bash(script)
            self.assertEqual(res.returncode, expected_rc, f"{label}: {res.stderr}")
            if expected_rc == 1:
                self.assertIn(f"WATCHDOG FAIL: {label} HTTP probe", res.stderr)

    def test_check_timer_liveness_states(self) -> None:
        fn_src = _extract_hermes_watchdog_fn("check_timer_liveness")
        self._write_stub(
            "date",
            'if [ "${1:-}" = "-d" ]; then\n'
            '  case "${2:-}" in\n'
            '    fresh) echo 1000 ;;\n'
            '    stale) echo 100 ;;\n'
            '    *) exit 1 ;;\n'
            '  esac\n'
            'else\n'
            '  echo 1500\n'
            'fi',
        )
        self._write_stub(
            "systemctl",
            'unit="$2"; prop="$4"\n'
            'case "${unit}:${prop}" in\n'
            '  missing.timer:LoadState) echo "not-found" ;;\n'
            '  *.timer:LoadState) echo "loaded" ;;\n'
            '  healthy.timer:LastTriggerUSec) echo "fresh" ;;\n'
            '  healthy.service:Result) echo "success" ;;\n'
            '  healthy.service:ActiveState) echo "inactive" ;;\n'
            '  healthy.service:ExecMainStartTimestamp) echo "fresh" ;;\n'
            '  stale.timer:LastTriggerUSec) echo "stale" ;;\n'
            '  stale.service:Result) echo "success" ;;\n'
            '  stale.service:ActiveState) echo "inactive" ;;\n'
            '  stale.service:ExecMainStartTimestamp) echo "fresh" ;;\n'
            '  fallback_ok.timer:LastTriggerUSec) echo "n/a" ;;\n'
            '  fallback_ok.timer:ActiveEnterTimestamp) echo "fresh" ;;\n'
            '  fallback_ok.service:Result) echo "success" ;;\n'
            '  fallback_ok.service:ActiveState) echo "inactive" ;;\n'
            '  fallback_ok.service:ExecMainStartTimestamp) echo "fresh" ;;\n'
            '  no_ts.timer:LastTriggerUSec) echo "n/a" ;;\n'
            '  no_ts.timer:ActiveEnterTimestamp) echo "n/a" ;;\n'
            '  svc_fail.timer:LastTriggerUSec) echo "fresh" ;;\n'
            '  svc_fail.service:Result) echo "exit-code" ;;\n'
            '  svc_fail.service:ActiveState) echo "failed" ;;\n'
            '  svc_fail.service:ExecMainStartTimestamp) echo "fresh" ;;\n'
            '  activating.timer:LastTriggerUSec) echo "fresh" ;;\n'
            '  activating.service:Result) echo "exit-code" ;;\n'
            '  activating.service:ActiveState) echo "activating" ;;\n'
            '  activating.service:ExecMainStartTimestamp) echo "fresh" ;;\n'
            'esac',
        )

        cases = (
            ("missing", 600, 0, ""),
            ("healthy", 600, 0, ""),
            ("stale", 600, 1, "last triggered 1400s ago (max 600s)"),
            ("fallback_ok", 600, 0, ""),
            ("no_ts", 600, 1, "has no LastTriggerUSec or ActiveEnterTimestamp"),
            ("svc_fail", 600, 1, "svc_fail.service last Result=exit-code"),
            ("activating", 600, 0, ""),
        )
        for unit, max_age, expected_rc, err_sub in cases:
            script = f'FAILED=0\n{fn_src}\ncheck_timer_liveness "{unit}" {max_age}\nexit "$FAILED"'
            res = self._run_bash(script)
            self.assertEqual(res.returncode, expected_rc, f"{unit}: {res.stderr}")
            if err_sub:
                self.assertIn(err_sub, res.stderr)

    def test_check_disk_headroom_thresholds(self) -> None:
        fn_src = _extract_hermes_watchdog_fn("check_disk_headroom")
        self._write_stub(
            "df",
            'mp="${*: -1}"\n'
            'case "$mp" in\n'
            '  /ok85) printf "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/root 100 85 15 85%% /ok85\n" ;;\n'
            '  /ok90) printf "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/root 100 90 10 90%% /ok90\n" ;;\n'
            '  /full91) printf "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/nvme 100 91 9 91%% /full91\n" ;;\n'
            '  *) printf "garbage-output\n" ;;\n'
            'esac',
        )

        for mp, expected_rc, err_sub in (
            ("/ok85", 0, ""),
            ("/ok90", 0, ""),
            ("/full91", 1, "/full91 disk usage at 91% (max 90%)"),
            ("/bad", 1, "unable to read disk usage for /bad"),
        ):
            script = f'FAILED=0\n{fn_src}\ncheck_disk_headroom "{mp}"\nexit "$FAILED"'
            res = self._run_bash(script)
            self.assertEqual(res.returncode, expected_rc, f"{mp}: {res.stderr}")
            if err_sub:
                self.assertIn(err_sub, res.stderr)


if __name__ == "__main__":
    unittest.main()
