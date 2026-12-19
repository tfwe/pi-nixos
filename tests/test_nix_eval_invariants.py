"""Structural NixOS configuration invariant tests (ADR D-48, Issue #9).

Evaluates ``scripts/nix-invariants.nix`` against ``.#nixosConfigurations.pi.config``
in a single batched ``nix eval --json`` call (or reuses the JSON cached by
``scripts/check.sh`` via ``PI_NIXOS_EVAL_JSON_FILE``).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
NIX_EXPR_PATH = REPO_ROOT / "scripts" / "nix-invariants.nix"

COMMS_SANDBOX_RW_PATHS: dict[str, list[str]] = {
    "whatsapp-spike-listener": ["/var/lib/comms/whatsapp-spike"],
    "digest-board": [
        "/var/lib/comms/digest-board",
        "/var/lib/hermes/scripts",
        "/var/lib/hermes/state",
    ],
    "jobsearch-serve": [
        "/var/lib/jobsearch/jobsearch",
        "/var/lib/jobsearch/.cache/Tectonic",
    ],
    "resume-drive-sync": ["/var/lib/ai-memory"],
    "hermes-shared-sync": ["/var/lib/hermes-shared"],
}

EXPECTED_SERVICE_USERS: dict[str, str] = {
    "supermemory": "aimem",
    "supermemory-tailscale-proxy": "aimem",
    "ai-mem-ingest": "aimem",
    "ai-mem-publish": "aimem",
    "skills-mutable-drive-sync": "aimem",
    "pi-nixos-drive-sync": "aimem",
    "supermemory-backup": "aimem",
    "resume-drive-sync": "aimem",
    "hermes-gateway": "hermes",
    "hermes-dashboard": "hermes",
    "hermes-state-snapshot": "hermes",
    "api-spend-breaker": "hermes",
    "hermes-trace-eval": "hermes",
    "staged-coder-watcher": "hermes",
    "whatsapp-spike-listener": "comms",
    "digest-board": "comms",
    "jobsearch-serve": "jobsearch",
    "hermes-shared-sync": "carlo",
    "govee-lights": "govee",
    "govee-lights-off": "govee",
    "govee-lights-astral": "govee",
    "llm-arbiter": "llm-arbiter",
}


def _load_nix_eval_json() -> dict[str, Any]:
    cached = os.environ.get("PI_NIXOS_EVAL_JSON_FILE", "").strip()
    if cached:
        path = Path(cached)
        if not path.is_file():
            raise AssertionError(f"PI_NIXOS_EVAL_JSON_FILE does not exist: {cached}")
        return json.loads(path.read_text(encoding="utf-8"))

    if os.environ.get("SKIP_NIX_EVAL", "0") == "1":
        raise unittest.SkipTest("SKIP_NIX_EVAL=1")

    nix_bin = shutil.which("nix")
    if nix_bin is None:
        raise unittest.SkipTest("nix binary not available on PATH")

    if not (REPO_ROOT / ".git").exists():
        raise unittest.SkipTest("not a git checkout; skipping flake nix eval")

    expr = NIX_EXPR_PATH.read_text(encoding="utf-8")
    proc = subprocess.run(  # noqa: S603 - fixed nix binary and repo-owned Nix expression
        [
            nix_bin,
            "eval",
            "--json",
            ".#nixosConfigurations.pi.config",
            "--apply",
            expr,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"nix eval failed ({proc.returncode}):\n{proc.stderr}")
    return json.loads(proc.stdout)



def _assert_hermes_group_invariants(cfg: dict[str, Any]) -> None:
    """Assert ADR D-52 user extraGroups and unit SupplementaryGroups invariants."""
    hermes_extra = cfg["users"]["hermes"]["extraGroups"]
    for group in ("hermes-shared", "systemd-journal"):
        assert group in hermes_extra, f"hermes user extraGroups missing {group!r}"
    for unit in ("hermes-gateway", "hermes-dashboard"):
        unit_groups = cfg["hermes"][unit]["supplementaryGroups"]
        for group in ("hermes-shared", "systemd-journal"):
            assert group in unit_groups, f"{unit} SupplementaryGroups missing {group!r}"


def _svc_setting(svc_cfg: dict[str, Any], key: str) -> Any:
    """Case-insensitive setting lookup so PascalCase systemd keys
    (``ProtectSystem``) and camelCase ``scripts/nix-invariants.nix`` keys
    (``protectSystem``) both resolve to the same value."""
    target = key.lower()
    for name, value in svc_cfg.items():
        if name.lower() == target:
            return value
    return None


def assert_app_flake_service_sandbox_parity(
    unit_name: str,
    svc_cfg: dict[str, Any],
    *,
    allow_private_devices_false: bool = False,
) -> None:
    """Assert the ADR D-42/D-45/D-49 sandbox parity baseline for an extracted
    app-flake service (``svc_cfg`` is a NixOS service eval dict)."""
    user = _svc_setting(svc_cfg, "User")
    assert user is not None and user != "carlo", (
        f"{unit_name}: User must be a dedicated unprivileged account, not carlo"
    )
    assert _svc_setting(svc_cfg, "ProtectSystem") == "strict", (
        f"{unit_name}: ProtectSystem must be 'strict'"
    )
    assert _svc_setting(svc_cfg, "ProtectHome") is True, f"{unit_name}: ProtectHome must be true"
    assert _svc_setting(svc_cfg, "PrivateTmp") is True, f"{unit_name}: PrivateTmp must be true"
    private_devices = _svc_setting(svc_cfg, "PrivateDevices")
    assert private_devices is True or (
        allow_private_devices_false and private_devices is False
    ), f"{unit_name}: PrivateDevices must be true or explicitly exempted"
    assert _svc_setting(svc_cfg, "NoNewPrivileges") is True, (
        f"{unit_name}: NoNewPrivileges must be true"
    )
    assert _svc_setting(svc_cfg, "UMask") == "0027", f"{unit_name}: UMask must be '0027'"
    assert _svc_setting(svc_cfg, "CapabilityBoundingSet") == "", (
        f"{unit_name}: CapabilityBoundingSet must be empty"
    )
    assert _svc_setting(svc_cfg, "AmbientCapabilities") == "", (
        f"{unit_name}: AmbientCapabilities must be empty"
    )
    assert _svc_setting(svc_cfg, "RestrictNamespaces") is True, (
        f"{unit_name}: RestrictNamespaces must be true"
    )
    assert _svc_setting(svc_cfg, "RestrictRealtime") is True, (
        f"{unit_name}: RestrictRealtime must be true"
    )
    assert _svc_setting(svc_cfg, "ProtectKernelLogs") is True, (
        f"{unit_name}: ProtectKernelLogs must be true"
    )
    assert _svc_setting(svc_cfg, "ProtectClock") is True, (
        f"{unit_name}: ProtectClock must be true"
    )
    assert _svc_setting(svc_cfg, "ProtectHostname") is True, (
        f"{unit_name}: ProtectHostname must be true"
    )
    assert _svc_setting(svc_cfg, "SystemCallArchitectures") == "native", (
        f"{unit_name}: SystemCallArchitectures must be 'native'"
    )
    assert "watchdog-alert@%n.service" in (_svc_setting(svc_cfg, "OnFailure") or []), (
        f"{unit_name}: OnFailure must include watchdog-alert@%n.service"
    )


def assert_govee_lights_service_parity(unit_name: str, svc_cfg: dict[str, Any]) -> None:
    """Assert ADR D-42/D-45/D-49 parity plus the govee-lights Bluetooth host
    contract: dedicated user, bluetooth supplementary group, and the documented
    PrivateDevices=false BLE hardware exemption."""
    assert "bluetooth" in (_svc_setting(svc_cfg, "SupplementaryGroups") or []), (
        f"{unit_name}: SupplementaryGroups must include 'bluetooth'"
    )
    assert_app_flake_service_sandbox_parity(
        unit_name, svc_cfg, allow_private_devices_false=True
    )


def assert_digest_board_service_parity(unit_name: str, svc_cfg: dict[str, Any]) -> None:
    """Assert ADR D-42/D-45/D-49/D-54 parity plus the digest-board comms
    contract: a dedicated unprivileged user (never carlo, never in the
    supplementary group hermes), draft-only Gmail and read-only WhatsApp
    guardrails, narrow ReadWritePaths scoping, and a Nix-store ExecStart.
    """
    # Baseline enforces a dedicated unprivileged User (never carlo) and
    # PrivateDevices = true with zero hardware exemptions for digest-board.
    assert_app_flake_service_sandbox_parity(unit_name, svc_cfg, allow_private_devices_false=False)
    supplementary = _svc_setting(svc_cfg, "SupplementaryGroups") or []
    assert "hermes" not in supplementary, (
        f"{unit_name}: 'hermes' must not be a supplementary group (ADR D-45)"
    )
    env = _svc_setting(svc_cfg, "Environment")
    env_items: list[str] = []
    if isinstance(env, list):
        env_items = [str(item) for item in env]
    elif isinstance(env, str):
        env_items = env.split()
    for required in ("GMAIL_MODE=draft-only", "WHATSAPP_READ_ONLY=1"):
        assert required in env_items, f"{unit_name}: Environment must include {required!r}"
    for forbidden in ("GMAIL_MODE=send", "WHATSAPP_READ_ONLY=0"):
        assert forbidden not in env_items, f"{unit_name}: Environment must not include {forbidden!r}"
    read_write = _svc_setting(svc_cfg, "ReadWritePaths") or []
    assert "/var/lib/comms/digest-board" in read_write, (
        f"{unit_name}: ReadWritePaths must include /var/lib/comms/digest-board"
    )
    assert "/var/lib/hermes" not in read_write, (
        f"{unit_name}: ReadWritePaths must not include broad /var/lib/hermes (ADR D-45)"
    )
    exec_start = _svc_setting(svc_cfg, "ExecStart")
    if exec_start is not None:
        exec_str = exec_start if isinstance(exec_start, str) else " ".join(map(str, exec_start))
        assert exec_str.startswith("/nix/store/"), (
            f"{unit_name}: ExecStart must resolve to an immutable Nix store path"
        )
        assert "/var/lib/" not in exec_str, (
            f"{unit_name}: ExecStart must not reference /var/lib/ app code"
        )
        assert "0.0.0.0" not in exec_str, (  # noqa: S104
            f"{unit_name}: ExecStart must not bind 0.0.0.0"
        )


def assert_jobsearch_serve_service_parity(unit_name: str, svc_cfg: dict[str, Any]) -> None:
    """Assert ADR D-42/D-45/D-49/D-54 parity plus the jobsearch-serve host contract."""
    assert_app_flake_service_sandbox_parity(unit_name, svc_cfg, allow_private_devices_false=False)
    assert _svc_setting(svc_cfg, "User") == "jobsearch", (
        f"{unit_name}: User must be 'jobsearch'"
    )
    supplementary = _svc_setting(svc_cfg, "SupplementaryGroups") or []
    assert "hermes" not in supplementary, (
        f"{unit_name}: 'hermes' must not be a supplementary group (ADR D-45)"
    )
    env = _svc_setting(svc_cfg, "Environment")
    env_items: list[str] = (
        [str(item) for item in env]
        if isinstance(env, list)
        else (env.split() if isinstance(env, str) else [])
    )
    assert "RESUME_FACTS_PATH=/var/lib/hermes-shared/resume/facts.yaml" in env_items, (
        f"{unit_name}: Environment must include RESUME_FACTS_PATH=/var/lib/hermes-shared/resume/facts.yaml"
    )
    assert any(item.startswith("TECTONIC_BIN=") for item in env_items), (
        f"{unit_name}: Environment must include a TECTONIC_BIN= entry"
    )
    read_write = _svc_setting(svc_cfg, "ReadWritePaths") or []
    for req_rw in ("/var/lib/jobsearch/jobsearch", "/var/lib/jobsearch/.cache/Tectonic"):
        assert req_rw in read_write, f"{unit_name}: ReadWritePaths must include {req_rw}"
    assert "/var/lib/hermes" not in read_write, (
        f"{unit_name}: ReadWritePaths must not include broad /var/lib/hermes (ADR D-45)"
    )
    exec_start = _svc_setting(svc_cfg, "ExecStart")
    if exec_start is not None:
        exec_str = exec_start if isinstance(exec_start, str) else " ".join(map(str, exec_start))
        assert exec_str.startswith("/nix/store/"), (
            f"{unit_name}: ExecStart must resolve to an immutable Nix store path"
        )
        assert "/var/lib/" not in exec_str, (
            f"{unit_name}: ExecStart must not reference /var/lib/ app code"
        )
        assert "0.0.0.0" not in exec_str, (  # noqa: S104
            f"{unit_name}: ExecStart must not bind 0.0.0.0"
        )


def assert_llm_arbiter_service_parity(unit_name: str, svc_cfg: dict[str, Any]) -> None:
    """Assert ADR D-42/D-45/D-49/D-54/D-86 parity for the llm-arbiter Pi gateway."""
    assert_app_flake_service_sandbox_parity(unit_name, svc_cfg, allow_private_devices_false=False)
    assert _svc_setting(svc_cfg, "User") == "llm-arbiter", (
        f"{unit_name}: User must be 'llm-arbiter'"
    )
    read_write = _svc_setting(svc_cfg, "ReadWritePaths") or []
    assert "/var/lib/llm-arbiter" in read_write, (
        f"{unit_name}: ReadWritePaths must include /var/lib/llm-arbiter"
    )
    assert "/var/lib/hermes" not in read_write, (
        f"{unit_name}: ReadWritePaths must not include /var/lib/hermes"
    )
    exec_start = _svc_setting(svc_cfg, "ExecStart")
    if exec_start is not None:
        exec_str = exec_start if isinstance(exec_start, str) else " ".join(map(str, exec_start))
        assert exec_str.startswith("/nix/store/"), (
            f"{unit_name}: ExecStart must resolve to an immutable Nix store path"
        )
        assert "/var/lib/" not in exec_str, (
            f"{unit_name}: ExecStart must not reference /var/lib/ app code"
        )
        assert "0.0.0.0" not in exec_str, (  # noqa: S104
            f"{unit_name}: ExecStart must not bind 0.0.0.0"
        )


def assert_whatsapp_spike_listener_service_parity(
    unit_name: str, svc_cfg: dict[str, Any]
) -> None:
    """Assert ADR D-06/D-42/D-45/D-49/D-54 parity for whatsapp-spike-listener."""
    assert_app_flake_service_sandbox_parity(unit_name, svc_cfg, allow_private_devices_false=False)
    assert _svc_setting(svc_cfg, "User") == "comms", f"{unit_name}: User must be 'comms'"
    supplementary = _svc_setting(svc_cfg, "SupplementaryGroups") or []
    assert "hermes" not in supplementary, (
        f"{unit_name}: 'hermes' must not be a supplementary group (ADR D-45)"
    )
    env = _svc_setting(svc_cfg, "Environment")
    env_items: list[str] = (
        [str(item) for item in env]
        if isinstance(env, list)
        else (env.split() if isinstance(env, str) else [])
    )
    for required in (
        "WHATSAPP_READ_ONLY=1",
        "ARM_READ_ONLY_GUARD=1",
        "HERMES_HOME=/var/lib/comms/whatsapp-spike",
    ):
        assert required in env_items, f"{unit_name}: Environment must include {required!r}"
    for forbidden in ("WHATSAPP_READ_ONLY=0", "ARM_READ_ONLY_GUARD=0"):
        assert forbidden not in env_items, f"{unit_name}: Environment must not include {forbidden!r}"
    read_write = _svc_setting(svc_cfg, "ReadWritePaths") or []
    assert "/var/lib/comms/whatsapp-spike" in read_write, (
        f"{unit_name}: ReadWritePaths must include /var/lib/comms/whatsapp-spike"
    )
    assert "/var/lib/hermes" not in read_write, (
        f"{unit_name}: ReadWritePaths must not include broad /var/lib/hermes (ADR D-45)"
    )
    exec_start = _svc_setting(svc_cfg, "ExecStart")
    if exec_start is not None:
        exec_str = exec_start if isinstance(exec_start, str) else " ".join(map(str, exec_start))
        assert exec_str.startswith("/nix/store/"), (
            f"{unit_name}: ExecStart must resolve to an immutable Nix store path"
        )
        assert "/var/lib/" not in exec_str, (
            f"{unit_name}: ExecStart must not reference /var/lib/ app code"
        )


DRIVE_WEAR_ALERT_UNIT = "watchdog-alert@%n.service"
DRIVE_WEAR_TIMER_ON_CALENDAR = "*-*-* 04:30:00"


def assert_drive_wear_monitor_invariants(dwm: dict[str, Any]) -> None:
    """Assert the Issue #91 drive-wear-monitor invariants exported by the
    ``driveWearMonitor`` key of ``scripts/nix-invariants.nix``: oneshot unit
    with strict sandboxing, /mnt/ssd-scoped writes, a daily 04:30 persistent
    timer wired to timers.target, watchdog-alert failure routing, and
    smartmontools in the system closure."""
    assert dwm["enabled"] is True, (
        "services.drive-wear-monitor.enable must be true on the Pi (Issue #91)"
    )
    assert dwm["type"] == "oneshot", (
        "drive-wear-monitor.service Type must be 'oneshot'"
    )
    assert dwm["protectSystem"] == "strict", (
        "drive-wear-monitor ProtectSystem must be 'strict'"
    )
    assert dwm["privateTmp"] is True, "drive-wear-monitor PrivateTmp must be true"
    assert dwm["noNewPrivileges"] is True, (
        "drive-wear-monitor NoNewPrivileges must be true"
    )
    assert "/mnt/ssd" in (dwm["readWritePaths"] or []), (
        "drive-wear-monitor ReadWritePaths must include /mnt/ssd"
    )
    assert "timers.target" in (dwm["timerWantedBy"] or []), (
        "drive-wear-monitor timer wantedBy must include 'timers.target'"
    )
    assert dwm["timerPersistent"] is True, (
        "drive-wear-monitor timer Persistent must be true"
    )
    assert dwm["timerOnCalendar"] == DRIVE_WEAR_TIMER_ON_CALENDAR, (
        f"drive-wear-monitor timer OnCalendar must be {DRIVE_WEAR_TIMER_ON_CALENDAR!r}"
    )
    assert DRIVE_WEAR_ALERT_UNIT in (dwm["onFailure"] or []), (
        f"drive-wear-monitor OnFailure must include {DRIVE_WEAR_ALERT_UNIT!r}"
    )
    assert dwm["smartmontools"] is True, (
        "smartmontools must be present in environment.systemPackages"
    )


class NixEvalInvariantsTest(unittest.TestCase):
    cfg: dict[str, Any]

    @classmethod
    def setUpClass(cls) -> None:
        cls.cfg = _load_nix_eval_json()

    def test_toplevel_and_core_os_invariants(self) -> None:
        cfg = self.cfg
        assert isinstance(cfg["toplevel"], str) and cfg["toplevel"].startswith("/nix/store/")
        assert "root" in cfg["trustedUsers"] and "@wheel" in cfg["trustedUsers"]
        assert cfg["nixLd"] is True
        assert cfg["ssdAutoFormat"] is False
        assert "nofail" in cfg["ssdOptions"]
        assert cfg["rtlDefaultDeps"] is False
        assert cfg["rtlRestartIfChanged"] is False
        assert cfg["rtlConditionPathIsMountPoint"] == "!/mnt/ssd"
        assert "mountpoint -q /mnt/ssd" in cfg["rtlScript"]
        assert cfg["oomd"]["enable"] is True
        assert cfg["oomd"]["enableSystemSlice"] is True
        assert "usb-storage.quirks=0bda:9210:u" in cfg["kernelParams"]

        udev = cfg["udevExtraRules"]
        assert 'ATTR{idVendor}=="2109"' in udev and 'ATTR{idProduct}=="3431"' in udev
        assert 'ATTR{idVendor}=="0bda"' in udev and 'ATTR{idProduct}=="9210"' in udev
        assert 'ATTR{power/control}="on"' in udev

    def test_sd_card_wear_mitigations(self) -> None:
        """Assert ADR D-83 SD-card write-amplification mitigations: root mount
        options (noatime, commit=60), tmpfs-backed /tmp, and volatile journald
        write caps exposed via ``scripts/nix-invariants.nix``."""
        cfg = self.cfg

        root_options = cfg["rootOptions"]
        if isinstance(root_options, str):
            root_options = root_options.split()
        assert "noatime" in root_options, (
            'root filesystem options must include "noatime" (ADR D-83)'
        )
        assert "commit=60" in root_options, (
            'root filesystem options must include "commit=60" (ADR D-83)'
        )

        assert cfg["tmpUseTmpfs"] is True, "boot.tmp.useTmpfs must be true (ADR D-83)"
        assert cfg["tmpTmpfsSize"] == "256M", (
            "boot.tmp.tmpfsSize must be '256M' (ADR D-83)"
        )

        journal_cfg = cfg["journaldJournalConf"]
        if isinstance(journal_cfg, list):
            journal_cfg = "\n".join(str(line) for line in journal_cfg)
        for required in (
            "Storage=volatile",
            "RuntimeMaxUse=64M",
            "RuntimeMaxFileSize=8M",
            "Compress=yes",
            "RateLimitIntervalSec=30s",
            "RateLimitBurst=1000",
        ):
            assert required in journal_cfg, (
                f"services.journald.settings.Journal must render {required!r} "
                "in /etc/systemd/journald.conf (ADR D-83)"
            )

    def test_drive_wear_monitor_invariants(self) -> None:
        """Assert the Issue #91 drive-wear-monitor invariants exposed via the
        ``driveWearMonitor`` key of ``scripts/nix-invariants.nix``."""
        assert "driveWearMonitor" in self.cfg, (
            "scripts/nix-invariants.nix must export a driveWearMonitor key"
        )
        assert_drive_wear_monitor_invariants(self.cfg["driveWearMonitor"])

    def test_network_firewall_and_samba_invariants(self) -> None:
        cfg = self.cfg
        assert cfg["sambaOpenFirewall"] is False
        assert cfg["sambaGlobal"].get("bind interfaces only") != "yes"
        assert "100.64.0.0/10" in str(cfg["sambaGlobal"].get("hosts allow", ""))
        assert cfg["sambaGlobal"].get("hosts deny") == "ALL"
        assert any("mountpoint -q /mnt/ssd" in str(cmd) for cmd in cfg["sambaSmbdExecStartPre"])
        assert "mnt-ssd.mount" in cfg["sambaSmbdWantedBy"]
        assert "mnt-ssd.mount" in cfg["sambaSmbdPartOf"]

        assert "tailscale0" not in cfg["firewallTrusted"]
        assert cfg["lanTCPPorts"] == [22]
        assert sorted(cfg["tailscalePorts"]) == [445, 2342, 6767, 8081, 8770, 8900, 9119, 9130]
        assert "--netfilter-mode=nodivert" in cfg["tailscaleFlags"]

    def test_system_packages_cli_and_no_browsers(self) -> None:
        pkg_names = [str(name) for name in self.cfg["systemPackageNames"]]
        assert any("local-llm-status" in name for name in pkg_names)
        forbidden = ("playwright", "chromium", "google-chrome", "puppeteer")
        for name in pkg_names:
            lowered = name.lower()
            for bad in forbidden:
                assert bad not in lowered, f"forbidden browser package in Pi closure: {name}"

    def test_service_users_and_group_isolation(self) -> None:
        users = self.cfg["users"]
        for acct in ("hermes", "aimem", "comms", "jobsearch", "photoprism", "govee", "llm-arbiter"):
            assert users[acct]["isSystemUser"] is True, f"{acct} must be a system user"

        assert self.cfg["hasHermesSharedGroup"] is True
        for acct in ("comms", "jobsearch", "aimem"):
            assert "hermes" not in users[acct]["extraGroups"], (
                f"{acct} must not be in supplementary group hermes"
            )
        assert "hermes-shared" in users["jobsearch"]["extraGroups"]
        assert "hermes-shared" in users["aimem"]["extraGroups"]
        assert "hermes-shared" in users["hermes"]["extraGroups"]
        assert "systemd-journal" in users["hermes"]["extraGroups"]

        for unit, expected_user in EXPECTED_SERVICE_USERS.items():
            actual = self.cfg["serviceUsers"][unit]
            assert actual == expected_user, f"{unit} User={actual!r}, expected {expected_user!r}"

    def test_sops_templates_and_permissions(self) -> None:
        sops = self.cfg["sops"]
        assert sops["smMachineIdOwner"] == "aimem"
        assert sops["smServerEnvMode"] == "0600"
        assert "SUPERMEMORY_INGEST_CONCURRENCY=1" in sops["smServerEnvContent"]
        assert sops["smClientEnvMode"] == "0440"
        assert "SUPERMEMORY_CONTAINER_TAG=drive-ai-memory" in sops["smClientEnvContent"]

        hse = sops["hermesSupermemoryEnv"]
        assert (hse["owner"], hse["group"], hse["mode"]) == ("root", "root", "0400")

        assert sops["localLlmStatusEnv"]["group"] == "hermes"
        assert sops["localLlmStatusEnv"]["mode"] == "0440"
        assert sops["wakePcEnv"]["group"] == "hermes"
        assert sops["wakePcEnv"]["mode"] == "0440"
        assert sops["hermesSshKnownHostsMode"] == "0400"
        assert "8900" in self.cfg["hostManifestText"]
        assert "govee-lights" in self.cfg["hostManifestText"]
        assert "8081" in self.cfg["hostManifestText"]
        assert "llm-arbiter" in self.cfg["hostManifestText"]

        hc = sops["hermesConfigYaml"]
        for required in (
            "file_read_max_chars: 16000",
            "max_bytes: 6000",
            "max_lines: 400",
            "creation_nudge_interval: 0",
            "context_length: 65536",
            "max_tokens: 6144",
            "preserve_thinking: false",
            "threshold: 0.30",
            "threshold_tokens: 18000",
            "request_timeout_seconds: 120",
            "api: http://127.0.0.1:8081/v1",
            "base_url: http://127.0.0.1:8081/v1",
            '- "gog gmail send*"',
            '- "*gog gmail send*"',
            '- "*gog * gmail send*"',
            '- "gog mail send*"',
            '- "*gog mail send*"',
            '- "*whatsapp*send*"',
            '- "*WHATSAPP_READ_ONLY=0*"',
            '- "*GMAIL_MODE=send*"',
        ):
            assert required in hc, f"hermes-config.yaml missing {required!r}"
        for retired in (
            "writer-route-gate",
            "claim-gate-hook",
            "openai-main/gpt-6-luna",
            "claude-opus-5-5-medium",
            "context_length: 131072",
            "max_tokens: 16384",
            "preserve_thinking: true",
            "file_read_max_chars: 20000",
            "max_bytes: 12000",
            "threshold_tokens: 32000",
            "threshold_tokens: 55000",
            "threshold_tokens: 22000",
        ):
            assert retired not in hc, f"retired setting {retired!r} in hermes-config.yaml"

        aux_comp = re.search(
            r"(?ms)^auxiliary:\n\s+compression:\n(.*?)(?:^\s+title_generation:|\Z)",
            hc,
        )
        assert aux_comp is not None, "hermes-config.yaml missing auxiliary.compression block"
        aux_block = aux_comp.group(1)
        assert "provider: auto" in aux_block
        assert 'model: ""' in aux_block
        assert "enable_thinking: false" in aux_block
        assert "provider: openrouter" not in aux_block
        assert "gemma-4" not in aux_block

        proxy_env = self.cfg["sops"]["smProxyEnv"]
        assert (proxy_env["owner"], proxy_env["group"], proxy_env["mode"]) == ("aimem", "aimem", "0400")
        assert "PI_TAILSCALE_IP=<SOPS:" in proxy_env["content"]
        assert "100." not in proxy_env["content"]
        assert "6767" in self.cfg["hostManifestText"]
        assert "tailscale0:6767" in self.cfg["hostManifestText"]
        assert "supermemory-tailscale-proxy.service" in self.cfg["hostManifestText"]

    def test_supermemory_and_drive_mirrors(self) -> None:
        sm = self.cfg["supermemory"]
        assert sm["timeoutStop"] == 60
        assert any(":/etc/machine-id" in p for p in sm["bindReadOnlyPaths"])
        assert sm["memoryHigh"] == "1200M"
        assert sm["memoryMax"] == "1600M"
        assert sm["memorySwapMax"] == "1G"
        assert sm["oomPolicy"] == "stop"
        assert sm["managedOOMMemoryPressure"] == "kill"
        assert sm["managedOOMMemoryPressureLimit"] == "75%"
        assert sm["limitCore"] == 0
        assert sm["ioSchedulingClass"] == "best-effort"
        assert sm["ioSchedulingPriority"] == 7
        assert sm["ioAccounting"] is True
        assert sm["ioWriteBandwidthMax"] == "/mnt/ssd 2M"
        assert sm["aiMemIngestInterval"] == "15min"
        assert any("mountpoint -q /mnt/ssd" in str(cmd) for cmd in sm["execStartPre"])
        assert "watchdog-alert@%n.service" in sm["onFailure"]
        assert "mnt-ssd.mount" in sm["wantedBy"]
        assert "multi-user.target" in sm["wantedBy"]

        proxy = self.cfg["supermemoryTailscaleProxy"]
        assert (proxy["user"], proxy["group"]) == ("aimem", "aimem")
        assert proxy["type"] == "simple"
        assert proxy["restart"] == "on-failure"
        assert proxy["restartSec"] == 5
        assert {"network-online.target", "tailscaled.service", "supermemory.service"}.issubset(proxy["after"])
        assert {"network-online.target", "tailscaled.service", "supermemory.service"}.issubset(proxy["wants"])
        assert "multi-user.target" in proxy["wantedBy"]
        assert "watchdog-alert@%n.service" in proxy["onFailure"]
        assert "supermemory-proxy.env" in str(proxy["environmentFile"])
        assert "/bin/socat " in proxy["execStart"]
        assert "TCP-LISTEN:6767,bind=${PI_TAILSCALE_IP},reuseaddr,fork" in proxy["execStart"]
        assert "TCP:127.0.0.1:6767" in proxy["execStart"]
        assert "0.0.0.0" not in proxy["execStart"]  # noqa: S104
        assert proxy["protectSystem"] == "strict"
        assert proxy["readWritePaths"] == []
        for flag in (
            "protectHome",
            "privateTmp",
            "privateDevices",
            "noNewPrivileges",
            "protectKernelTunables",
            "protectKernelModules",
            "protectControlGroups",
            "lockPersonality",
            "restrictSUIDSGID",
        ):
            assert proxy[flag] is True, f"supermemoryTailscaleProxy {flag} is not True"

        aimem = self.cfg["aimemServices"]
        assert set(aimem.keys()) == {
            "supermemory",
            "supermemory-tailscale-proxy",
            "ai-mem-ingest",
            "ai-mem-publish",
            "supermemory-backup",
            "skills-mutable-drive-sync",
            "pi-nixos-drive-sync",
        }
        for unit, svc in aimem.items():
            assert "watchdog-alert@%n.service" in svc["onFailure"], f"{unit} missing OnFailure"
            assert svc["umask"] == "0027", f"{unit} UMask={svc['umask']!r}"
            for flag in (
                "protectKernelLogs",
                "protectClock",
                "protectHostname",
                "restrictNamespaces",
                "restrictRealtime",
            ):
                assert svc[flag] is True, f"{unit} {flag} must be true"
            assert svc["capabilityBoundingSet"] == "", f"{unit} CapabilityBoundingSet must be empty"
            assert svc["ambientCapabilities"] == "", f"{unit} AmbientCapabilities must be empty"
            assert svc["systemCallArchitectures"] == "native", f"{unit} SystemCallArchitectures"

        bk_env = self.cfg["supermemoryBackupEnv"]
        assert any("SUPERMEMORY_BACKUP_SOPS_YAML=" in str(e) for e in bk_env)

        dm = self.cfg["driveMirrors"]
        for key in ("skillsMutableExecStart", "piNixosExecStart"):
            cmd = dm[key]
            assert "ai-mem-repo-sync-drive.py" in cmd
            assert "rclone" not in cmd
            assert "AI-Memory" not in cmd
        assert dm["skillsMutableTimerUnit"] == "skills-mutable-drive-sync.service"
        assert dm["piNixosTimerUnit"] == "pi-nixos-drive-sync.service"

    def test_hermes_services_sandboxing_and_bindings(self) -> None:
        for unit in ("hermes-gateway", "hermes-dashboard"):
            svc = self.cfg["hermes"][unit]
            assert svc["user"] == "hermes"
            assert "hermes-shared" in svc["supplementaryGroups"]
            assert "systemd-journal" in svc["supplementaryGroups"]
            assert svc["noNewPrivs"] is True
            assert svc["umask"] == "0027"
            assert svc["protectSystem"] == "strict"
            assert svc["protectHome"] is True
            assert svc["privateTmp"] is True
            assert svc["readWritePaths"] == ["/var/lib/hermes"]
            assert svc["readOnlyPaths"] == ["/var/lib/hermes-shared", "/etc/host-manifest.md"]
            assert not any(p.lstrip("-").startswith("/home/") for p in svc["envFiles"])
            assert "HERMES_MANAGED=nixos" in svc["environment"]
            assert "HERMES_HOME_MODE=0750" in svc["environment"]
            assert "GMAIL_MODE=draft-only" in svc["environment"]
            assert "GMAIL_MODE=send" not in svc["environment"]
            assert "supermemory.service" in svc["after"]

        hd_exec = self.cfg["hermes"]["hermes-dashboard"]["execStart"]
        assert "0.0.0.0" not in hd_exec and "HERMES_DASHBOARD_HOST" in hd_exec  # noqa: S104
        assert self.cfg["hermesHomePermsPath"] == "/var/lib/hermes/auth.json"
        _assert_hermes_group_invariants(self.cfg)

    def test_hermes_home_perms_trigger_storm_guard(self) -> None:
        """Assert ADR D-84 bounds hermes-home-perms away from /var/lib/hermes
        directory churn by watching auth.json with trigger/start limits and
        a 15-minute fallback timer."""
        hp = self.cfg["hermesHomePerms"]
        assert hp["pathChanged"] == "/var/lib/hermes/auth.json"
        assert hp["pathChanged"] != "/var/lib/hermes"
        assert hp["pathUnit"] == "hermes-home-perms.service"
        assert hp["pathTriggerInterval"] == "30s"
        assert hp["pathTriggerBurst"] == 5
        assert hp["serviceStartLimitInterval"] == 60
        assert hp["serviceStartLimitBurst"] == 10
        assert "timers.target" in hp["timerWantedBy"]
        assert hp["timerOnBoot"] == "2min"
        assert hp["timerInterval"] == "15min"
        assert hp["timerUnit"] == "hermes-home-perms.service"

    def test_watchdogs_snapshot_spend_breaker_and_trace_eval(self) -> None:
        wd = self.cfg["watchdogs"]
        assert wd["hasAntigravityDaemon"] is True
        assert wd["hasWatchdogAlert"] is True
        assert "watchdog-alert@%n.service" in wd["watchdogOnFailure"]

        snap = wd["snapshot"]
        assert (snap["user"], snap["group"], snap["umask"]) == ("hermes", "hermes", "0027")
        assert snap["noNewPrivs"] is True
        assert "watchdog-alert@%n.service" in snap["onFailure"]
        assert "hermes-state-snapshot.py" in snap["execStart"]
        assert "multi-user.target" in snap["pathWantedBy"]
        assert snap["pathChanged"] == "/var/lib/hermes/skills-mutable"
        assert snap["pathUnit"] == "hermes-state-snapshot.service"
        assert snap["pathTriggerInterval"] == "30s"
        assert snap["pathTriggerBurst"] == 3
        assert "timers.target" in snap["timerWantedBy"]
        assert snap["timerUnit"] == "hermes-state-snapshot.service"

        sb = wd["spendBreaker"]
        assert (sb["user"], sb["group"], sb["umask"]) == ("hermes", "hermes", "0027")
        assert sb["noNewPrivs"] is True
        assert "watchdog-alert@%n.service" in sb["onFailure"]
        assert any(c.startswith("telegram_chat_id:") for c in sb["creds"])
        assert any(c.startswith("supermemory_openai_api_key:") for c in sb["creds"])

        te = wd["traceEval"]
        assert (te["user"], te["group"], te["umask"]) == ("hermes", "hermes", "0027")
        assert te["noNewPrivs"] is True
        assert te["protectSystem"] == "strict"
        assert te["protectHome"] is True
        assert te["privateTmp"] is True
        assert te["readWritePaths"] == ["/var/lib/hermes"]
        assert "watchdog-alert@%n.service" in te["onFailure"]
        for arg in (
            "--require-traces",
            "--strict",
            "--since-hours 24",
            "--state-db /var/lib/hermes/state.db",
            "--output-dir /var/lib/hermes/state/eval-scorecards",
            "--trend-days 7 --fail-on-regression",
        ):
            assert arg in te["execStart"], f"hermes-trace-eval missing {arg!r}"
        assert "timers.target" in te["timerWantedBy"]
        assert te["timerUnit"] == "hermes-trace-eval.service"

        wa = wd["watchdogAlert"]
        assert (wa["user"], wa["group"], wa["umask"]) == ("hermes", "hermes", "0027")
        assert any(c.startswith("telegram_chat_id:") for c in wa["creds"])
        assert wa["protectSystem"] == "strict"
        for flag in (
            "noNewPrivileges",
            "protectHome",
            "privateTmp",
            "privateDevices",
            "protectKernelTunables",
            "protectKernelModules",
            "protectControlGroups",
            "protectKernelLogs",
            "protectClock",
            "protectHostname",
            "lockPersonality",
            "restrictSUIDSGID",
            "restrictNamespaces",
            "restrictRealtime",
        ):
            assert wa[flag] is True, f"watchdog-alert@ {flag} must be true"
        assert wa["capabilityBoundingSet"] == ""
        assert wa["ambientCapabilities"] == ""
        assert wa["systemCallArchitectures"] == "native"
        assert "watchdog-alert" in wa["execStart"]

        hw = wd["hermesWatchdog"]
        assert hw["noNewPrivileges"] is True
        assert hw["protectSystem"] == "strict"
        assert hw["protectHome"] is True
        assert hw["privateTmp"] is True
        assert "supermemory-tailscale-proxy" in hw["script"]
        assert ":6767/" in hw["script"]
        assert "govee-lights" in hw["script"]
        assert ":8900/" in hw["script"]
        assert "llm-arbiter" in hw["script"]
        assert ":8081/health" in hw["script"]
        assert "Result" in hw["script"]

        scw = wd["stagedCoderWatcher"]
        assert (scw["user"], scw["group"], scw["umask"]) == ("hermes", "hermes", "0027")
        assert scw["timeoutStartSec"] == "90s"
        assert scw["memoryMax"] == "64M"
        assert scw["cpuQuota"] == "20%"
        assert "watchdog-alert@%n.service" in scw["onFailure"]
        assert len(scw["envFiles"]) >= 1
        assert any(c.startswith("telegram_chat_id:") for c in scw["creds"])
        assert scw["readWritePaths"] == ["/var/lib/hermes/state"]
        assert scw["protectSystem"] == "strict"
        for flag in (
            "noNewPrivileges",
            "protectHome",
            "privateTmp",
            "privateDevices",
            "protectKernelTunables",
            "protectKernelModules",
            "protectControlGroups",
            "protectKernelLogs",
            "protectClock",
            "protectHostname",
            "lockPersonality",
            "restrictSUIDSGID",
            "restrictNamespaces",
            "restrictRealtime",
        ):
            assert scw[flag] is True, f"staged-coder-watcher {flag} must be true"
        assert scw["capabilityBoundingSet"] == ""
        assert scw["ambientCapabilities"] == ""
        assert scw["systemCallArchitectures"] == "native"
        assert "staged-coder-watcher" in scw["execStart"]
        assert "--wsl-run /run/current-system/sw/bin/wsl-run" in scw["execStart"]
        assert "timers.target" in scw["timerWantedBy"]
        assert scw["timerUnit"] == "staged-coder-watcher.service"
        assert scw["timerOnBootSec"] == "2min"
        assert scw["timerOnUnitActiveSec"] == "2min"
        assert scw["timerPersistent"] is False

    def test_comms_sandboxing_read_only_locks_and_photoprism(self) -> None:
        comms = self.cfg["commsSandbox"]
        for unit, rw in COMMS_SANDBOX_RW_PATHS.items():
            c = comms[unit]
            assert c["protectSystem"] == "strict"
            if unit == "hermes-shared-sync":
                assert c["protectHome"] == "read-only"
                assert c["group"] == "hermes-shared"
            else:
                assert c["protectHome"] is True
            for flag in (
                "privateTmp",
                "privateDevices",
                "noNewPrivileges",
                "protectKernelTunables",
                "protectKernelModules",
                "protectControlGroups",
                "protectKernelLogs",
                "protectClock",
                "protectHostname",
                "lockPersonality",
                "restrictSUIDSGID",
                "restrictNamespaces",
                "restrictRealtime",
            ):
                assert c[flag] is True, f"{unit} {flag} must be true"
            assert c["systemCallArchitectures"] == "native"
            assert c["capabilityBoundingSet"] == ""
            assert c["ambientCapabilities"] == ""
            assert c["umask"] == "0027"
            assert c["readWritePaths"] == rw, f"{unit} ReadWritePaths={c['readWritePaths']}"

        # D-49: typed external workload contracts + read-only entrypoint locks + OnFailure alerts
        workloads = self.cfg["piCommsWorkloads"]
        expected_entrypoints = {
            "whatsapp-spike-listener": ("whatsappSpike", "/var/lib/comms/whatsapp-spike/listen.mjs"),
            "resume-drive-sync": ("resumeDriveSync", "/var/lib/ai-memory/resume/sync_drive.py"),
        }
        for unit, (opt_key, entrypoint) in expected_entrypoints.items():
            w = workloads[opt_key]
            assert w["enable"] is True
            assert w["entrypoint"] == entrypoint
            assert not entrypoint.startswith("/home/")
            assert entrypoint in comms[unit]["readOnlyPaths"], (
                f"{unit} must pin entrypoint read-only (D-49): {comms[unit]['readOnlyPaths']}"
            )
        for oneshot in ("resume-drive-sync", "hermes-shared-sync"):
            assert "watchdog-alert@%n.service" in comms[oneshot]["onFailure"]

        wa_env = comms["whatsapp-spike-listener"]["environment"]
        assert "WHATSAPP_READ_ONLY=1" in wa_env
        assert "ARM_READ_ONLY_GUARD=1" in wa_env
        assert "HERMES_HOME=/var/lib/comms/whatsapp-spike" in wa_env
        assert "WHATSAPP_READ_ONLY=0" not in wa_env

        db_env = comms["digest-board"]["environment"]
        assert "GMAIL_MODE=draft-only" in db_env
        assert "WHATSAPP_READ_ONLY=1" in db_env
        assert "GMAIL_MODE=send" not in db_env
        assert "/var/lib/hermes" not in comms["digest-board"]["readWritePaths"]

        js_exec = comms["jobsearch-serve"]["execStart"]
        assert "0.0.0.0" not in js_exec and "JOBSEARCH_HOST" in js_exec  # noqa: S104

        pp = self.cfg["photoprism"]
        assert pp["dynamicUser"] is False
        assert pp["hostEnv"] is None
        assert any("photoprism.env" in str(p) for p in pp["envFiles"])
        assert "mnt-ssd.mount" in pp["after"]
        assert "tailscaled.service" in pp["after"]
        assert "mnt-ssd.mount" in pp["wantedBy"]
        assert "multi-user.target" in pp["wantedBy"]
        assert "watchdog-alert@%n.service" in pp["onFailure"]
        assert pp["protectSystem"] == "strict"
        for flag in (
            "noNewPrivileges",
            "protectHome",
            "privateTmp",
            "privateDevices",
            "protectKernelTunables",
            "protectKernelModules",
            "protectControlGroups",
            "protectKernelLogs",
            "protectClock",
            "protectHostname",
            "lockPersonality",
            "restrictSUIDSGID",
            "restrictNamespaces",
            "restrictRealtime",
        ):
            assert pp[flag] is True, f"photoprism {flag} must be true"
        assert pp["capabilityBoundingSet"] == ""
        assert pp["ambientCapabilities"] == ""
        assert pp["systemCallArchitectures"] == "native"
        for rw in ("/mnt/ssd/photos", "/mnt/ssd/photoprism-storage"):
            assert rw in pp["readWritePaths"]
        assert pp["timeoutStartSec"] == 300
        assert pp["importPathEnv"] == "/mnt/ssd/photoprism-storage/import"
        assert all(str(p).startswith("/") for p in pp["readWritePaths"])
        assert "/mnt/ssd/photoprism-storage/import" in pp["readWritePaths"]

    def test_govee_lights_live_module_parity(self) -> None:
        cfg = self.cfg
        assert cfg["bluetoothEnable"] is True
        assert cfg["hasBluetoothGroup"] is True
        gl = cfg["goveeLights"]
        assert_govee_lights_service_parity("govee-lights", gl)
        assert "bluetooth.service" in gl["after"]
        assert "bluetooth.service" in gl["wants"]
        assert gl["privateNetwork"] is False
        for fam in ("AF_BLUETOOTH", "AF_UNIX", "AF_INET"):
            assert fam in gl["restrictAddressFamilies"], f"govee-lights missing {fam}"
        assert "0.0.0.0" not in gl["execStart"]  # noqa: S104
        assert any("govee-lights.env" in str(p) for p in gl["envFiles"])
        assert gl["offTimerUnit"] == "govee-lights-off.service"
        assert gl["astralTimerUnit"] == "govee-lights-astral.service"
        assert (gl["sopsEnv"]["owner"], gl["sopsEnv"]["group"], gl["sopsEnv"]["mode"]) == (
            "govee",
            "govee",
            "0400",
        )
        assert (
            gl["sopsDevices"]["owner"],
            gl["sopsDevices"]["group"],
            gl["sopsDevices"]["mode"],
        ) == ("govee", "govee", "0400")
        assert "bluetooth" in cfg["users"]["govee"]["extraGroups"]
        assert "hermes" not in cfg["users"]["govee"]["extraGroups"]

    def test_digest_board_live_module_parity(self) -> None:
        db = self.cfg["digestBoard"]
        assert_digest_board_service_parity("digest-board", db)
        assert db["user"] == "comms" and db["group"] == "comms"
        assert "DIGEST_BOARD_PORT=9130" in db["environment"]
        assert any("digest-board.env" in str(p) for p in db["envFiles"])
        assert "tailscaled.service" in db["after"]
        assert "supermemory.service" in db["after"]
        assert (db["sopsEnv"]["owner"], db["sopsEnv"]["group"], db["sopsEnv"]["mode"]) == (
            "comms",
            "comms",
            "0400",
        )

    def test_jobsearch_serve_live_module_parity(self) -> None:
        js = self.cfg["jobsearchServe"]
        assert_jobsearch_serve_service_parity("jobsearch-serve", js)
        assert js["user"] == "jobsearch" and js["group"] == "jobsearch"
        assert js["restartPreventExitStatus"] == 78
        assert any("jobsearch-serve.env" in str(p) for p in js["envFiles"])
        assert "tailscaled.service" in js["after"]
        assert (js["sopsEnv"]["owner"], js["sopsEnv"]["group"], js["sopsEnv"]["mode"]) == (
            "jobsearch",
            "jobsearch",
            "0400",
        )

    def test_llm_arbiter_live_module_parity(self) -> None:
        la = self.cfg["llmArbiter"]
        assert_llm_arbiter_service_parity("llm-arbiter", la)
        assert la["user"] == "llm-arbiter" and la["group"] == "llm-arbiter"
        assert "ARBITER_ROLE=gateway" in la["environment"]
        assert "ARBITER_BIND_PORT=8081" in la["environment"]
        assert "ARBITER_STATE_FILE=/var/lib/llm-arbiter/state.json" in la["environment"]
        for fam in ("AF_UNIX", "AF_INET"):
            assert fam in la["restrictAddressFamilies"], f"llm-arbiter missing {fam}"
        assert any("llm-arbiter.env" in str(p) for p in la["envFiles"])
        assert "tailscaled.service" in la["after"]
        assert (la["sopsEnv"]["owner"], la["sopsEnv"]["group"], la["sopsEnv"]["mode"]) == (
            "llm-arbiter",
            "llm-arbiter",
            "0400",
        )
        assert "hermes" not in self.cfg["users"]["llm-arbiter"]["extraGroups"]

    def test_tmpfiles_rules_invariants(self) -> None:
        rules = [str(r) for r in self.cfg["tmpfilesRules"]]
        for exact in (
            "d /var/lib/hermes/state/tasks 0750 hermes hermes 14d",
            "d /var/lib/hermes/state/eval-scorecards 0750 hermes hermes 30d",
            "z /var/lib/hermes 0750 hermes hermes -",
            "e /var/lib/hermes/cache/pruned 0750 hermes hermes 2d",
            "e /var/lib/hermes/cache/terminal-output 0750 hermes hermes 2d",
            "d /var/lib/jobsearch/.cache/Tectonic 0755 jobsearch jobsearch -",
            "d /var/lib/comms/whatsapp-spike/state 0750 comms comms -",
        ):
            assert exact in rules, f"missing tmpfiles rule: {exact}"
        for prefix in ("L+ /var/lib/hermes/.ignore ", "L+ /var/lib/hermes/.managed "):
            assert any(r.startswith(prefix) for r in rules), f"missing tmpfiles prefix: {prefix}"
        bad_777 = [r for r in rules if re.search(r"(?:0777|\s777\s)", r)]
        assert not bad_777, f"world-writable tmpfiles rule found: {bad_777}"

    def test_supermemory_remote_mcp_invariants(self) -> None:
        mcp = self.cfg["supermemoryMcpHttp"]
        assert mcp["enabled"] is True
        assert "--host 127.0.0.1 --port 6768" in mcp["execStart"]
        assert "0.0.0.0" not in mcp["execStart"]  # noqa: S104
        for flag in (
            "dynamicUser",
            "noNewPrivileges",
            "privateTmp",
            "privateDevices",
            "protectHome",
            "protectKernelTunables",
            "protectKernelModules",
            "protectControlGroups",
            "protectKernelLogs",
            "protectClock",
            "protectHostname",
            "lockPersonality",
            "restrictSUIDSGID",
            "restrictNamespaces",
            "restrictRealtime",
        ):
            assert mcp[flag] is True, f"supermemoryMcpHttp {flag} must be True"
        assert mcp["protectSystem"] == "strict"
        assert mcp["restrictAddressFamilies"] == ["AF_INET"]
        assert mcp["capabilityBoundingSet"] == ""
        assert mcp["ambientCapabilities"] == ""
        assert mcp["systemCallArchitectures"] == "native"
        assert mcp["umask"] == "0077"
        assert mcp["memoryHigh"] == "128M"
        assert mcp["memoryMax"] == "256M"
        assert "watchdog-alert@%n.service" in mcp["onFailure"]
        assert (mcp["envOwner"], mcp["envGroup"], mcp["envMode"]) == ("root", "root", "0400")
        for key in (
            "SUPERMEMORY_API_KEY=<SOPS:",
            "SUPERMEMORY_MCP_OAUTH_CLIENT_ID=<SOPS:",
            "SUPERMEMORY_MCP_OAUTH_CLIENT_SECRET=<SOPS:",
        ):
            assert key in mcp["envContent"], f"missing SOPS placeholder {key!r} in supermemory-mcp-http.env"
        for port in (80, 443, 6768):
            assert port not in self.cfg["lanTCPPorts"], f"port {port} must not be open on LAN"
        assert 6768 not in self.cfg["tailscalePorts"], "port 6768 must stay loopback-only"
        if self.cfg["wslSweMcpHttp"]["enabled"]:
            assert "SUPERMEMORY_MCP_EXTRA_SUBPATH_DISCOVERY=/swe:mcp:swe" in mcp["environment"]

    def test_wsl_swe_remote_mcp_invariants(self) -> None:
        mcp = self.cfg["wslSweMcpHttp"]
        assert 6769 not in self.cfg["lanTCPPorts"], "port 6769 must not be open on LAN"
        assert 6769 not in self.cfg["tailscalePorts"], "port 6769 must stay loopback-only"
        if not mcp["enabled"]:
            assert mcp["unitDefined"] is False
            return
        assert mcp["unitDefined"] is True
        assert mcp["user"] == "hermes"
        assert mcp["group"] == "hermes"
        assert "--host 127.0.0.1 --port 6769 --base-path /swe" in mcp["execStart"]
        assert "WSL_SWE_MCP_BASE_PATH=/swe" in mcp["environment"]
        assert "0.0.0.0" not in mcp["execStart"]  # noqa: S104
        assert mcp["restrictAddressFamilies"] == ["AF_INET", "AF_INET6"]
        assert mcp["readWritePaths"] == []
        assert "watchdog-alert@%n.service" in mcp["onFailure"]
        assert (mcp["envOwner"], mcp["envGroup"], mcp["envMode"]) == ("root", "root", "0400")
        for key in (
            "WSL_SWE_MCP_OAUTH_CLIENT_ID=<SOPS:",
            "WSL_SWE_MCP_OAUTH_CLIENT_SECRET=<SOPS:",
        ):
            assert key in mcp["envContent"], f"missing SOPS placeholder {key!r} in wsl-swe-mcp-http.env"



class HermesGroupInvariantFailureModeTest(unittest.TestCase):
    """Negative tests ensuring ADR D-52 group assertions reject missing groups."""

    @staticmethod
    def _valid_fixture() -> dict[str, Any]:
        return {
            "users": {
                "hermes": {"extraGroups": ["hermes-shared", "systemd-journal"]},
            },
            "hermes": {
                "hermes-gateway": {
                    "supplementaryGroups": ["hermes-shared", "systemd-journal"],
                },
                "hermes-dashboard": {
                    "supplementaryGroups": ["hermes-shared", "systemd-journal"],
                },
            },
        }

    def test_valid_fixture_passes(self) -> None:
        _assert_hermes_group_invariants(self._valid_fixture())

    def test_missing_supplementary_or_extra_groups_rejected(self) -> None:
        cases: list[tuple[str, dict[str, Any]]] = []

        stripped_dash_shared = self._valid_fixture()
        stripped_dash_shared["hermes"]["hermes-dashboard"]["supplementaryGroups"] = [
            "systemd-journal",
        ]
        cases.append(("dashboard_missing_hermes_shared", stripped_dash_shared))

        stripped_dash_journal = self._valid_fixture()
        stripped_dash_journal["hermes"]["hermes-dashboard"]["supplementaryGroups"] = [
            "hermes-shared",
        ]
        cases.append(("dashboard_missing_systemd_journal", stripped_dash_journal))

        stripped_gw_all = self._valid_fixture()
        stripped_gw_all["hermes"]["hermes-gateway"]["supplementaryGroups"] = []
        cases.append(("gateway_missing_all_supplementary_groups", stripped_gw_all))

        stripped_user_journal = self._valid_fixture()
        stripped_user_journal["users"]["hermes"]["extraGroups"] = ["hermes-shared"]
        cases.append(("hermes_user_missing_systemd_journal", stripped_user_journal))

        for case_name, fixture in cases:
            with self.subTest(case=case_name), self.assertRaises(AssertionError):
                _assert_hermes_group_invariants(fixture)


class AppFlakeInvariantParityBaselineTest(unittest.TestCase):
    """Positive and negative failure-mode tests for the ADR D-54 app-flake
    sandbox parity baseline (mirrors HermesGroupInvariantFailureModeTest)."""

    @staticmethod
    def _valid_fixture() -> dict[str, Any]:
        return {
            "User": "digestboard",
            "ProtectSystem": "strict",
            "ProtectHome": True,
            "PrivateTmp": True,
            "PrivateDevices": True,
            "NoNewPrivileges": True,
            "UMask": "0027",
            "CapabilityBoundingSet": "",
            "AmbientCapabilities": "",
            "RestrictNamespaces": True,
            "RestrictRealtime": True,
            "ProtectKernelLogs": True,
            "ProtectClock": True,
            "ProtectHostname": True,
            "SystemCallArchitectures": "native",
            "OnFailure": ["watchdog-alert@%n.service"],
        }

    def test_valid_fixture_passes(self) -> None:
        assert_app_flake_service_sandbox_parity("digest-board", self._valid_fixture())

    def test_private_devices_false_requires_explicit_opt_in(self) -> None:
        fixture = self._valid_fixture()
        fixture["PrivateDevices"] = False
        with self.assertRaises(AssertionError):
            assert_app_flake_service_sandbox_parity("govee-lights", fixture)
        assert_app_flake_service_sandbox_parity(
            "govee-lights", fixture, allow_private_devices_false=True
        )

    def test_regressions_rejected(self) -> None:
        cases: list[tuple[str, dict[str, Any]]] = []

        carlo_user = self._valid_fixture()
        carlo_user["User"] = "carlo"
        cases.append(("user_carlo", carlo_user))

        no_protect_home = self._valid_fixture()
        no_protect_home["ProtectHome"] = False
        cases.append(("protect_home_false", no_protect_home))

        missing_on_failure = self._valid_fixture()
        del missing_on_failure["OnFailure"]
        cases.append(("missing_on_failure", missing_on_failure))

        caps = self._valid_fixture()
        caps["CapabilityBoundingSet"] = "CAP_NET_BIND_SERVICE"
        cases.append(("nonempty_capability_bounding_set", caps))

        for key in ("RestrictRealtime", "ProtectKernelLogs", "ProtectClock", "ProtectHostname"):
            false_case = self._valid_fixture()
            false_case[key] = False
            cases.append((f"{key.lower()}_false", false_case))
            omitted_case = self._valid_fixture()
            del omitted_case[key]
            cases.append((f"missing_{key.lower()}", omitted_case))

        missing_user = self._valid_fixture()
        del missing_user["User"]
        cases.append(("missing_user", missing_user))

        protect_system_full = self._valid_fixture()
        protect_system_full["ProtectSystem"] = "full"
        cases.append(("protect_system_full", protect_system_full))

        umask_0022 = self._valid_fixture()
        umask_0022["UMask"] = "0022"
        cases.append(("umask_0022", umask_0022))

        no_new_privileges_false = self._valid_fixture()
        no_new_privileges_false["NoNewPrivileges"] = False
        cases.append(("no_new_privileges_false", no_new_privileges_false))

        private_devices_false = self._valid_fixture()
        private_devices_false["PrivateDevices"] = False
        cases.append(("private_devices_false_without_opt_in", private_devices_false))

        empty_on_failure = self._valid_fixture()
        empty_on_failure["OnFailure"] = []
        cases.append(("empty_on_failure", empty_on_failure))

        system_call_x86_64 = self._valid_fixture()
        system_call_x86_64["SystemCallArchitectures"] = "x86-64"
        cases.append(("system_call_architectures_x86_64", system_call_x86_64))

        for case_name, fixture in cases:
            with self.subTest(case=case_name), self.assertRaises(AssertionError):
                assert_app_flake_service_sandbox_parity("digest-board", fixture)

    def test_camel_case_nix_invariants_keys_pass(self) -> None:
        # scripts/nix-invariants.nix emits camelCase keys; the parity helper must
        # resolve them case-insensitively against the PascalCase systemd baseline.
        camel_case = {
            "user": "digestboard",
            "protectSystem": "strict",
            "protectHome": True,
            "privateTmp": True,
            "privateDevices": True,
            "noNewPrivileges": True,
            "uMask": "0027",
            "capabilityBoundingSet": "",
            "ambientCapabilities": "",
            "restrictNamespaces": True,
            "restrictRealtime": True,
            "protectKernelLogs": True,
            "protectClock": True,
            "protectHostname": True,
            "systemCallArchitectures": "native",
            "onFailure": ["watchdog-alert@%n.service"],
        }
        assert_app_flake_service_sandbox_parity("digest-board", camel_case)


class GoveeLightsFixtureParityTest(unittest.TestCase):
    """ADR D-54 govee-lights fixture: pass mode and negative failure modes."""

    @staticmethod
    def _valid_fixture() -> dict[str, Any]:
        return {
            "User": "govee",
            "SupplementaryGroups": ["bluetooth"],
            "ProtectSystem": "strict",
            "ProtectHome": True,
            "PrivateTmp": True,
            "PrivateDevices": False,  # documented BLE hardware exemption
            "NoNewPrivileges": True,
            "UMask": "0027",
            "CapabilityBoundingSet": "",
            "AmbientCapabilities": "",
            "RestrictNamespaces": True,
            "RestrictRealtime": True,
            "ProtectKernelLogs": True,
            "ProtectClock": True,
            "ProtectHostname": True,
            "SystemCallArchitectures": "native",
            "OnFailure": ["watchdog-alert@%n.service"],
        }

    def test_valid_fixture_passes(self) -> None:
        assert_govee_lights_service_parity("govee-lights", self._valid_fixture())

    def test_regressions_rejected(self) -> None:
        cases: list[tuple[str, dict[str, Any]]] = []

        carlo_user = self._valid_fixture()
        carlo_user["User"] = "carlo"
        cases.append(("user_carlo", carlo_user))

        no_bluetooth_group = self._valid_fixture()
        no_bluetooth_group["SupplementaryGroups"] = []
        cases.append(("missing_bluetooth_group", no_bluetooth_group))

        missing_group_key = self._valid_fixture()
        del missing_group_key["SupplementaryGroups"]
        cases.append(("missing_supplementary_groups_key", missing_group_key))

        weakened_home = self._valid_fixture()
        weakened_home["ProtectHome"] = False
        cases.append(("protect_home_false", weakened_home))

        weakened_system = self._valid_fixture()
        weakened_system["ProtectSystem"] = "full"
        cases.append(("protect_system_full", weakened_system))

        weakened_nnp = self._valid_fixture()
        weakened_nnp["NoNewPrivileges"] = False
        cases.append(("no_new_privileges_false", weakened_nnp))

        weakened_tmppriv = self._valid_fixture()
        weakened_tmppriv["PrivateTmp"] = False
        cases.append(("private_tmp_false", weakened_tmppriv))

        for case_name, fixture in cases:
            with self.subTest(case=case_name), self.assertRaises(AssertionError):
                assert_govee_lights_service_parity("govee-lights", fixture)


class DigestBoardFixtureParityTest(unittest.TestCase):
    """ADR D-54 digest-board fixture: pass mode and negative failure modes."""

    @staticmethod
    def _valid_fixture() -> dict[str, Any]:
        return {
            "User": "comms",
            "ProtectSystem": "strict",
            "ProtectHome": True,
            "PrivateTmp": True,
            "PrivateDevices": True,  # no hardware exemption for digest-board
            "NoNewPrivileges": True,
            "UMask": "0027",
            "CapabilityBoundingSet": "",
            "AmbientCapabilities": "",
            "RestrictNamespaces": True,
            "RestrictRealtime": True,
            "ProtectKernelLogs": True,
            "ProtectClock": True,
            "ProtectHostname": True,
            "SystemCallArchitectures": "native",
            "OnFailure": ["watchdog-alert@%n.service"],
            "Environment": [
                "GMAIL_MODE=draft-only",
                "WHATSAPP_READ_ONLY=1",
                "WHATSAPP_SPIKE=/var/lib/comms/whatsapp-spike",
                "HERMES_HOME=/var/lib/hermes",
            ],
            "ReadWritePaths": [
                "/var/lib/comms/digest-board",
                "/var/lib/hermes/scripts",
                "/var/lib/hermes/state",
            ],
            "ExecStart": "/nix/store/00000000000000000000000000000000-digest-board/bin/digest-board",
        }

    def test_valid_fixture_passes(self) -> None:
        assert_digest_board_service_parity("digest-board", self._valid_fixture())

    def test_regressions_rejected(self) -> None:
        cases: list[tuple[str, dict[str, Any]]] = []

        user_carlo = self._valid_fixture()
        user_carlo["User"] = "carlo"
        cases.append(("user_carlo", user_carlo))

        hermes_group = self._valid_fixture()
        hermes_group["SupplementaryGroups"] = ["hermes"]
        cases.append(("hermes_supplementary_group", hermes_group))

        private_devices_false = self._valid_fixture()
        private_devices_false["PrivateDevices"] = False
        cases.append(("private_devices_false", private_devices_false))

        gmail_send = self._valid_fixture()
        gmail_send["Environment"] = [*gmail_send["Environment"], "GMAIL_MODE=send"]
        cases.append(("gmail_mode_send", gmail_send))

        missing_gmail = self._valid_fixture()
        missing_gmail["Environment"] = [
            item for item in missing_gmail["Environment"] if not item.startswith("GMAIL_MODE=")
        ]
        cases.append(("missing_gmail_draft_only", missing_gmail))

        whatsapp_off = self._valid_fixture()
        whatsapp_off["Environment"] = [*whatsapp_off["Environment"], "WHATSAPP_READ_ONLY=0"]
        cases.append(("whatsapp_read_only_disabled", whatsapp_off))

        broad_rw = self._valid_fixture()
        broad_rw["ReadWritePaths"] = [*broad_rw["ReadWritePaths"], "/var/lib/hermes"]
        cases.append(("broad_var_lib_hermes_rw", broad_rw))

        imperative_exec = self._valid_fixture()
        imperative_exec["ExecStart"] = (
            "/nix/store/00000000000000000000000000000000-python3/bin/python3 "
            "/var/lib/comms/digest-board/server.py"
        )
        cases.append(("imperative_var_lib_execstart", imperative_exec))

        no_watchdog = self._valid_fixture()
        no_watchdog["OnFailure"] = []
        cases.append(("missing_on_failure", no_watchdog))

        for case_name, fixture in cases:
            with self.subTest(case=case_name), self.assertRaises(AssertionError):
                assert_digest_board_service_parity("digest-board", fixture)


class JobsearchServeFixtureParityTest(unittest.TestCase):
    """ADR D-54 jobsearch-serve fixture: pass mode and negative failure modes."""

    @staticmethod
    def _valid_fixture() -> dict[str, Any]:
        return {
            "User": "jobsearch",
            "SupplementaryGroups": ["hermes-shared"],
            "ProtectSystem": "strict",
            "ProtectHome": True,
            "PrivateTmp": True,
            "PrivateDevices": True,
            "NoNewPrivileges": True,
            "UMask": "0027",
            "CapabilityBoundingSet": "",
            "AmbientCapabilities": "",
            "RestrictNamespaces": True,
            "RestrictRealtime": True,
            "ProtectKernelLogs": True,
            "ProtectClock": True,
            "ProtectHostname": True,
            "SystemCallArchitectures": "native",
            "OnFailure": ["watchdog-alert@%n.service"],
            "Environment": [
                "RESUME_FACTS_PATH=/var/lib/hermes-shared/resume/facts.yaml",
                "TECTONIC_BIN=/nix/store/00000000000000000000000000000000-tectonic/bin/tectonic",
                "PATH=/run/current-system/sw/bin",
            ],
            "ReadWritePaths": [
                "/var/lib/jobsearch/jobsearch",
                "/var/lib/jobsearch/.cache/Tectonic",
            ],
            "ExecStart": "/nix/store/00000000000000000000000000000000-jobsearch-serve/bin/jobsearch-serve --host ${JOBSEARCH_HOST} --port 8770",
        }

    def test_valid_fixture_passes(self) -> None:
        assert_jobsearch_serve_service_parity("jobsearch-serve", self._valid_fixture())

    def test_regressions_rejected(self) -> None:
        mutations: list[tuple[str, dict[str, Any]]] = []
        for name, key, val in (
            ("user_carlo", "User", "carlo"),
            ("wrong_user", "User", "comms"),
            ("hermes_supplementary_group", "SupplementaryGroups", ["hermes"]),
            ("private_devices_false", "PrivateDevices", False),
            ("missing_on_failure", "OnFailure", []),
            ("missing_resume_facts", "Environment", ["TECTONIC_BIN=/nix/store/x/bin/tectonic"]),
            ("missing_tectonic_bin", "Environment", ["RESUME_FACTS_PATH=/var/lib/hermes-shared/resume/facts.yaml"]),
            ("missing_jobsearch_rw", "ReadWritePaths", ["/var/lib/jobsearch/.cache/Tectonic"]),
            ("missing_tectonic_cache_rw", "ReadWritePaths", ["/var/lib/jobsearch/jobsearch"]),
            ("broad_var_lib_hermes_rw", "ReadWritePaths", ["/var/lib/jobsearch/jobsearch", "/var/lib/jobsearch/.cache/Tectonic", "/var/lib/hermes"]),
            ("imperative_var_lib_execstart", "ExecStart", "/nix/store/00000000000000000000000000000000-python3/bin/python3 /var/lib/jobsearch/jobsearch/jobsearch/serve.py"),
            ("bind_all_interfaces_execstart", "ExecStart", "/nix/store/00000000000000000000000000000000-jobsearch-serve/bin/jobsearch-serve --host 0.0.0.0 --port 8770"),
        ):
            fx = self._valid_fixture()
            fx[key] = val
            mutations.append((name, fx))
        missing_user = self._valid_fixture()
        del missing_user["User"]
        mutations.append(("missing_user", missing_user))

        for case_name, fixture in mutations:
            with self.subTest(case=case_name), self.assertRaises(AssertionError):
                assert_jobsearch_serve_service_parity("jobsearch-serve", fixture)


class WhatsappSpikeListenerFixtureParityTest(unittest.TestCase):
    """ADR D-54 whatsapp-spike-listener fixture: pass mode and negative failure modes."""

    @staticmethod
    def _valid_fixture() -> dict[str, Any]:
        return {
            "User": "comms",
            "SupplementaryGroups": [],
            "ProtectSystem": "strict",
            "ProtectHome": True,
            "PrivateTmp": True,
            "PrivateDevices": True,
            "NoNewPrivileges": True,
            "UMask": "0027",
            "CapabilityBoundingSet": "",
            "AmbientCapabilities": "",
            "RestrictNamespaces": True,
            "RestrictRealtime": True,
            "ProtectKernelLogs": True,
            "ProtectClock": True,
            "ProtectHostname": True,
            "SystemCallArchitectures": "native",
            "OnFailure": ["watchdog-alert@%n.service"],
            "Environment": [
                "WHATSAPP_READ_ONLY=1",
                "ARM_READ_ONLY_GUARD=1",
                "HERMES_HOME=/var/lib/comms/whatsapp-spike",
                "PATH=/run/current-system/sw/bin",
            ],
            "ReadWritePaths": ["/var/lib/comms/whatsapp-spike"],
            "ExecStart": "/nix/store/00000000000000000000000000000000-whatsapp-spike-listener/bin/whatsapp-spike-listener",
        }

    def test_valid_fixture_passes(self) -> None:
        assert_whatsapp_spike_listener_service_parity(
            "whatsapp-spike-listener", self._valid_fixture()
        )

    def test_regressions_rejected(self) -> None:
        mutations: list[tuple[str, dict[str, Any]]] = []
        for name, key, val in (
            ("user_carlo", "User", "carlo"),
            ("wrong_user", "User", "hermes"),
            ("hermes_supplementary_group", "SupplementaryGroups", ["hermes"]),
            ("private_devices_false", "PrivateDevices", False),
            ("missing_on_failure", "OnFailure", []),
            ("missing_whatsapp_read_only", "Environment", ["ARM_READ_ONLY_GUARD=1", "HERMES_HOME=/var/lib/comms/whatsapp-spike"]),
            ("whatsapp_read_only_zero", "Environment", ["WHATSAPP_READ_ONLY=0", "ARM_READ_ONLY_GUARD=1", "HERMES_HOME=/var/lib/comms/whatsapp-spike"]),
            ("missing_arm_read_only_guard", "Environment", ["WHATSAPP_READ_ONLY=1", "HERMES_HOME=/var/lib/comms/whatsapp-spike"]),
            ("arm_read_only_guard_zero", "Environment", ["WHATSAPP_READ_ONLY=1", "ARM_READ_ONLY_GUARD=0", "HERMES_HOME=/var/lib/comms/whatsapp-spike"]),
            ("missing_hermes_home", "Environment", ["WHATSAPP_READ_ONLY=1", "ARM_READ_ONLY_GUARD=1"]),
            ("missing_state_rw", "ReadWritePaths", []),
            ("broad_var_lib_hermes_rw", "ReadWritePaths", ["/var/lib/comms/whatsapp-spike", "/var/lib/hermes"]),
            ("imperative_var_lib_execstart", "ExecStart", "/nix/store/00000000000000000000000000000000-nodejs/bin/node /var/lib/comms/whatsapp-spike/listen.mjs"),
        ):
            fx = self._valid_fixture()
            fx[key] = val
            mutations.append((name, fx))
        missing_user = self._valid_fixture()
        del missing_user["User"]
        mutations.append(("missing_user", missing_user))

        for case_name, fixture in mutations:
            with self.subTest(case=case_name), self.assertRaises(AssertionError):
                assert_whatsapp_spike_listener_service_parity("whatsapp-spike-listener", fixture)



class LlmArbiterFixtureParityTest(unittest.TestCase):
    """ADR D-54 / D-86 llm-arbiter fixture: pass mode and negative failure modes."""

    @staticmethod
    def _valid_fixture() -> dict[str, Any]:
        return {
            "User": "llm-arbiter",
            "ProtectSystem": "strict",
            "ProtectHome": True,
            "PrivateTmp": True,
            "PrivateDevices": True,
            "NoNewPrivileges": True,
            "UMask": "0027",
            "CapabilityBoundingSet": "",
            "AmbientCapabilities": "",
            "RestrictNamespaces": True,
            "RestrictRealtime": True,
            "ProtectKernelLogs": True,
            "ProtectClock": True,
            "ProtectHostname": True,
            "SystemCallArchitectures": "native",
            "OnFailure": ["watchdog-alert@%n.service"],
            "ReadWritePaths": ["/var/lib/llm-arbiter"],
            "ExecStart": "/nix/store/00000000000000000000000000000000-llm-arbiter/bin/llm-arbiter",
        }

    def test_valid_fixture_passes(self) -> None:
        assert_llm_arbiter_service_parity("llm-arbiter", self._valid_fixture())

    def test_regressions_rejected(self) -> None:
        for name, key, val in (
            ("user_carlo", "User", "carlo"),
            ("wrong_user", "User", "hermes"),
            ("private_devices_false", "PrivateDevices", False),
            ("missing_on_failure", "OnFailure", []),
            ("missing_state_rw", "ReadWritePaths", []),
            ("hermes_rw", "ReadWritePaths", ["/var/lib/llm-arbiter", "/var/lib/hermes"]),
            ("imperative_execstart", "ExecStart", "/nix/store/00000000000000000000000000000000-python3/bin/python3 /var/lib/llm-arbiter/server.py"),
        ):
            fx = self._valid_fixture()
            fx[key] = val
            with self.subTest(case=name), self.assertRaises(AssertionError):
                assert_llm_arbiter_service_parity("llm-arbiter", fx)


class WslSweRemoteMcpModuleSourceTest(unittest.TestCase):
    """ADR D-89 static module source checks (run even when disabled / SKIP_NIX_EVAL=1)."""

    def test_module_declares_hardened_loopback_unit(self) -> None:
        mod_text = (REPO_ROOT / "modules" / "wsl-swe-remote-mcp.nix").read_text(encoding="utf-8")
        for required in (
            "systemd.services.wsl-swe-mcp-http",
            'User = "hermes";',
            'Group = "hermes";',
            "--host 127.0.0.1 --port 6769 --base-path /swe",
            "WSL_SWE_MCP_BASE_PATH=/swe",
            'mode = "0400";',
            'watchdog-alert@%n.service',
            'ProtectSystem = "strict";',
            "ProtectHome = true;",
            "NoNewPrivileges = true;",
            'MemoryMax = "256M";',
            'RestrictAddressFamilies = [ "AF_INET" "AF_INET6" ];',
        ):
            assert required in mod_text, f"modules/wsl-swe-remote-mcp.nix missing {required!r}"
        assert "0.0.0.0" not in mod_text  # noqa: S104
        assert "ReadWritePaths" not in mod_text
        sm_text = (REPO_ROOT / "modules" / "supermemory-remote-mcp.nix").read_text(encoding="utf-8")
        assert "SUPERMEMORY_MCP_EXTRA_SUBPATH_DISCOVERY=/swe:mcp:swe" in sm_text
        decisions_text = (REPO_ROOT / "docs" / "DECISIONS.md").read_text(encoding="utf-8")
        assert "| **D-91** |" in decisions_text


class DriveWearMonitorFixtureParityTest(unittest.TestCase):
    """Issue #91 drive-wear-monitor eval-dict fixture: pass mode and negative
    failure modes mirroring ``scripts/nix-invariants.nix`` driveWearMonitor."""

    @staticmethod
    def _valid_fixture() -> dict[str, Any]:
        return {
            "enabled": True,
            "onFailure": [DRIVE_WEAR_ALERT_UNIT],
            "type": "oneshot",
            "protectSystem": "strict",
            "privateTmp": True,
            "noNewPrivileges": True,
            "readWritePaths": ["/mnt/ssd"],
            "timerWantedBy": ["timers.target"],
            "timerPersistent": True,
            "timerOnCalendar": DRIVE_WEAR_TIMER_ON_CALENDAR,
            "smartmontools": True,
        }

    def test_valid_fixture_passes(self) -> None:
        assert_drive_wear_monitor_invariants(self._valid_fixture())

    def test_regressions_rejected(self) -> None:
        for name, key, val in (
            ("disabled_service", "enabled", False),
            ("wrong_type", "type", "simple"),
            ("protect_system_not_strict", "protectSystem", "yes"),
            ("private_tmp_false", "privateTmp", False),
            ("no_new_privileges_false", "noNewPrivileges", False),
            ("missing_ssd_rw", "readWritePaths", ["/var/lib"]),
            ("timer_not_wanted", "timerWantedBy", []),
            ("timer_not_persistent", "timerPersistent", False),
            ("timer_on_calendar_null", "timerOnCalendar", None),
            ("wrong_on_calendar", "timerOnCalendar", "*-*-* 05:00:00"),
            ("missing_watchdog_alert", "onFailure", []),
            ("smartmontools_missing", "smartmontools", False),
        ):
            fx = self._valid_fixture()
            fx[key] = val
            with self.subTest(case=name), self.assertRaises(AssertionError):
                assert_drive_wear_monitor_invariants(fx)


class DriveWearMonitorModuleSourceTest(unittest.TestCase):
    """Issue #91 static module/host source checks (run even when
    SKIP_NIX_EVAL=1): option defaults, script env contract, and unit/timer
    wiring declared in modules/drive-wear-monitor.nix."""

    def test_module_declares_contract(self) -> None:
        mod_text = (REPO_ROOT / "modules" / "drive-wear-monitor.nix").read_text(
            encoding="utf-8"
        )
        for required in (
            'default = "/dev/sda";',
            'default = "sntrealtek";',
            "default = 80;",
            "default = 70;",
            "default = 2.0;",
            'default = "/mnt/ssd/state/drive-wear-monitor";',
            "history.jsonl",
            'Type = "oneshot";',
            f'OnFailure = [ "{DRIVE_WEAR_ALERT_UNIT}" ];',
            f'OnCalendar = "{DRIVE_WEAR_TIMER_ON_CALENDAR}";',
            "Persistent = true;",
            'RandomizedDelaySec = "10min";',
            'wantedBy = [ "timers.target" ];',
            'ReadWritePaths = [ "/mnt/ssd" ];',
            "pkgs.smartmontools",
            "../pkgs/drive-wear-monitor.py",
            "DRIVE_WEAR_SMARTCTL=",
            "DRIVE_WEAR_DEVICE=",
            "DRIVE_WEAR_SAT=",
            "DRIVE_WEAR_PCT_MAX=",
            "DRIVE_WEAR_TEMP_MAX=",
            "DRIVE_WEAR_MMC_GB_MAX=",
            "DRIVE_WEAR_STATE_DIR=",
            "DRIVE_WEAR_HISTORY=",
        ):
            assert required in mod_text, (
                f"modules/drive-wear-monitor.nix missing {required!r}"
            )

    def test_host_enables_service(self) -> None:
        host_text = (REPO_ROOT / "hosts" / "pi" / "configuration.nix").read_text(
            encoding="utf-8"
        )
        assert "../../modules/drive-wear-monitor.nix" in host_text, (
            "hosts/pi/configuration.nix must import modules/drive-wear-monitor.nix"
        )
        assert "services.drive-wear-monitor.enable = true;" in host_text, (
            "hosts/pi/configuration.nix must enable services.drive-wear-monitor"
        )


if __name__ == "__main__":
    unittest.main()
