#!/usr/bin/env bash
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

echo "[1/14] Checking for untracked .nix files (flakes ignore untracked files)..."
UNTRACKED_NIX="$(git ls-files --others --exclude-standard -- '*.nix')"
if [ -n "$UNTRACKED_NIX" ]; then
  echo "FAIL: Untracked .nix files found. Run 'git add' before evaluating:"
  echo "$UNTRACKED_NIX"
  exit 1
fi

echo "[2/14] Checking secrets/pi.yaml is SOPS-encrypted and no plaintext keys are tracked (D-03)..."
if ! grep -q "^sops:" secrets/pi.yaml; then
  echo "FAIL (D-03): secrets/pi.yaml is missing SOPS metadata and may be plaintext!"
  exit 1
fi
if git grep -qE 'tskey-auth-|AGE-SECRET-KEY-|BEGIN OPENSSH PRIVATE KEY' -- ':!scripts/check.sh'; then
  echo "FAIL (D-03): Potential plaintext secret detected in tracked files:"
  git grep -nE 'tskey-auth-|AGE-SECRET-KEY-|BEGIN OPENSSH PRIVATE KEY' -- ':!scripts/check.sh'
  exit 1
fi

# Issue #18: block hardcoded machine-id, numeric Telegram IDs, and local PII denylist
if git grep -nE 'writeText.*machine-id' -- '*.nix' >/dev/null 2>&1; then
  echo "FAIL (Issue #18): Hardcoded writeText machine-id detected in .nix files"
  exit 1
fi
if git grep -nE "(chat_id|user_id):[[:space:]]*['\"]?[0-9]{6,}" -- modules/ >/dev/null 2>&1; then
  echo "FAIL (Issue #18): Hardcoded numeric Telegram chat_id/user_id detected in modules/"
  exit 1
fi
if [ -f .git/info/pii-denylist.txt ] && [ -s .git/info/pii-denylist.txt ]; then
  if git grep -niF -f .git/info/pii-denylist.txt -- ':!secrets/pi.yaml' >/dev/null 2>&1; then
    echo "FAIL (Issue #18): PII denylist match found in tracked files"
    exit 1
  fi
fi

# Ratchet: supermemory_legacy_machine_id must be readable by supermemory.service (aimem, ADR D-42)
if ! awk '/sops\.secrets\.supermemory_legacy_machine_id = \{/,/\};/' modules/memory.nix | grep -q 'owner = "aimem";'; then
  echo "FAIL: sops.secrets.supermemory_legacy_machine_id must set owner = \"aimem\" for supermemory.service"
  exit 1
fi

echo "[3/14] Checking nix.settings.trusted-users is preserved (D-01)..."
if ! grep -q 'trusted-users.*@wheel' hosts/pi/configuration.nix; then
  echo "FAIL (D-01): hosts/pi/configuration.nix must keep trusted-users = [ \"root\" \"@wheel\" ];"
  exit 1
fi

echo "[4/14] Checking nixos-hardware raspberry-pi-4 module is not imported (D-02)..."
if grep -q 'nixos-hardware\.nixosModules\.raspberry-pi-4' flake.nix hosts/pi/configuration.nix; then
  echo "FAIL (D-02): Do not import nixos-hardware.nixosModules.raspberry-pi-4 (triggers QEMU kernel compile)."
  exit 1
fi

echo "[5/14] Checking no destructive autoFormat/mkfs targets /mnt/ssd (D-09)..."
if git grep -qE 'autoFormat\s*=\s*true' -- '*.nix'; then
  echo "FAIL (D-09): autoFormat = true is forbidden in Nix configs (protects /mnt/ssd)."
  exit 1
fi
if ! grep -q 'DefaultDependencies = false;' hosts/pi/configuration.nix; then
  echo "FAIL (D-13): hosts/pi/configuration.nix must set unitConfig.DefaultDependencies = false; on rtl9210-usb-reset."
  exit 1
fi

echo "[6/14] Checking Samba stays tailnet-only without bind interfaces only (D-10)..."
if grep -qE 'openFirewall\s*=\s*true|"bind interfaces only"\s*=\s*"yes"' hosts/pi/configuration.nix; then
  echo "FAIL (D-10): Samba must keep openFirewall = false and omit bind interfaces only = yes."
  exit 1
fi

echo "[7/14] Checking Supermemory module invariants (D-08, D-11, D-12)..."
if ! grep -q 'programs\.nix-ld\.enable = true;' modules/memory.nix; then
  echo "FAIL (D-11): modules/memory.nix must enable programs.nix-ld.enable = true for supermemory-server."
  exit 1
fi
if ! grep -q 'BindReadOnlyPaths' modules/memory.nix; then
  echo "FAIL (D-12): modules/memory.nix must bind-mount legacy /etc/machine-id via BindReadOnlyPaths."
  exit 1
fi
if ! grep -q 'mode = "0600";' modules/memory.nix || ! grep -q 'SUPERMEMORY_CONTAINER_TAG=drive-ai-memory' modules/memory.nix; then
  echo "FAIL (D-08): modules/memory.nix must keep mode 0600 env templates and container drive-ai-memory."
  exit 1
fi
if grep -q 'install\.sh' modules/memory.nix; then
  echo "FAIL (D-08): Never reference vendor install.sh in modules/memory.nix."
  exit 1
fi

echo "[8/14] Checking Hermes Managed Mode invariants (D-04, D-05)..."
# Issue #8: Hermes services must run as dedicated unprivileged hermes user
if ! grep -q 'users.users.hermes =' modules/hermes.nix; then
  echo "FAIL (Issue #8): Dedicated unprivileged hermes user missing in modules/hermes.nix"
  exit 1
fi
if grep -q 'User = "carlo"' modules/hermes.nix; then
  echo "FAIL (Issue #8): Hermes services in modules/hermes.nix must not run as User = carlo"
  exit 1
fi
SOUL_LINES="$(wc -l < modules/hermes/SOUL.md)"
if [ "$SOUL_LINES" -gt 100 ]; then
  echo "FAIL (D-04): modules/hermes/SOUL.md has $SOUL_LINES lines (must be <= 100)."
  exit 1
fi
for pat in 'file_read_max_chars: 20000' 'max_bytes: 12000' 'creation_nudge_interval: 0' 'skills-core' 'skills-mutable' 'hermes-gateway' 'hermes-dashboard'; do
  if ! grep -q "$pat" modules/hermes.nix; then
    echo "FAIL (D-04/D-05): modules/hermes.nix is missing required setting/unit: $pat"
    exit 1
  fi
done
if grep -qE 'writer-route-gate|claim-gate-hook|sync\.sh|openai-main/gpt-6-luna|claude-opus-5-5-medium' modules/hermes.nix modules/hermes/SOUL.md; then
  echo "FAIL (D-04/D-05): Retired plugin, script, or model detected in Hermes config/SOUL."
  exit 1
fi
PLUGINS_FOUND="$(find modules/hermes/plugins -mindepth 1 -maxdepth 1 -exec basename {} \; | sort | tr '\n' ' ')"
if [ "$PLUGINS_FOUND" != "advanced-delegation context-breaker dispatch-envelope-gate local-supermemory " ]; then
  echo "FAIL: Expected only the 4 active plugins in modules/hermes/plugins/, got: $PLUGINS_FOUND"
  exit 1
fi

echo "[9/14] Checking Drive repo mirror service do not use rclone or target AI-Memory..."
# Check only the new service definitions, not the whole file
if awk '/systemd\.services\.skills-mutable-drive-sync/,/^  };/' modules/memory.nix | grep -q 'rclone'; then
  echo "FAIL: rclone detected in new drive mirror services (forbidden)"
  exit 1
fi
if awk '/systemd\.services\.skills-mutable-drive-sync/,/^  };/' modules/memory.nix | grep -q 'AI-Memory'; then
  echo "FAIL: AI-Memory path detected in new drive mirror services (forbidden)"
  exit 1
fi
# Verify skills-mutable-drive-sync service exists
if ! grep -q "systemd.services.skills-mutable-drive-sync" modules/memory.nix; then
  echo "FAIL: Missing systemd.services.skills-mutable-drive-sync in modules/memory.nix"
  exit 1
fi
if ! grep -q "systemd.timers.skills-mutable-drive-sync" modules/memory.nix; then
  echo "FAIL: Missing systemd.timers.skills-mutable-drive-sync in modules/memory.nix"
  exit 1
fi
if ! grep -q "systemd.services.pi-nixos-drive-sync" modules/memory.nix; then
  echo "FAIL: Missing systemd.services.pi-nixos-drive-sync in modules/memory.nix"
  exit 1
fi
if ! grep -q "systemd.timers.pi-nixos-drive-sync" modules/memory.nix; then
  echo "FAIL: Missing systemd.timers.pi-nixos-drive-sync in modules/memory.nix"
  exit 1
fi
if ! grep -q 'check_drive_sync_freshness' modules/watchdogs.nix || ! grep -q 'pi-nixos-mirror-manifest.json' modules/watchdogs.nix; then
  echo "FAIL: Drive sync freshness check missing from modules/watchdogs.nix"
  exit 1
fi
# Verify ai-mem-repo-sync-drive.py stays readable Markdown + fail-closed + excludes secrets/
if grep -qE 'tarfile|\.tar\.gz|clone --mirror' modules/ai-mem/ai-mem-repo-sync-drive.py; then
  echo "FAIL: ai-mem-repo-sync-drive.py must export readable Markdown, not tarballs or bare mirrors"
  exit 1
fi
if ! grep -q 'scan_for_secrets' modules/ai-mem/ai-mem-repo-sync-drive.py || ! grep -q '"secrets"' modules/ai-mem/ai-mem-repo-sync-drive.py; then
  echo "FAIL: ai-mem-repo-sync-drive.py missing fail-closed secret scan or secrets/ exclusion"
  exit 1
fi
if ! python3 modules/ai-mem/ai-mem-repo-sync-drive.py --repo pi-nixos --source . --dry-run >/dev/null; then
  echo "FAIL: ai-mem-repo-sync-drive.py --repo pi-nixos --source . --dry-run failed"
  exit 1
fi

echo "[10/14] Checking agy coding lanes, spend breaker, & Persistence Law watchdogs (D-05)..."
for pat in 'antigravity-cli-daemon' 'WARN_USD=7' 'HARD_USD=10' 'free-only-openrouter' 'hermes-watchdog' 'hermes-state-snapshot' 'hermes-trace-eval' 'eval-hermes-traces'; do
  if ! grep -q "$pat" modules/watchdogs.nix; then
    echo "FAIL (D-05): modules/watchdogs.nix is missing required setting/unit: $pat"
    exit 1
  fi
done
if grep -qE 'claude-opus-5-5-medium|openai-main/gpt-6-luna' modules/watchdogs.nix; then
  echo "FAIL (D-05): Retired model detected in modules/watchdogs.nix."
  exit 1
fi

echo "[11/14] Checking read-only comms & PhotoPrism invariants (D-06)..."
for pat in 'whatsapp-spike-listener' 'ARM_READ_ONLY_GUARD=1' 'GMAIL_MODE=draft-only' 'digest-board' 'jobsearch-serve' 'services\.photoprism' 'resume-drive-sync'; do
  if ! grep -qE "$pat" modules/comms.nix; then
    echo "FAIL (D-06): modules/comms.nix is missing required setting/service: $pat"
    exit 1
  fi
done
if grep -qE 'WHATSAPP_READ_ONLY=0|GMAIL_MODE=send' modules/comms.nix; then
  echo "FAIL (D-06): Autonomous WhatsApp/Gmail sending is forbidden in modules/comms.nix."
  exit 1
fi

echo "[12/14] Running static linters (ruff, shellcheck, statix, mypy)..."
run_static_linters() {
  echo "  -> ruff check ."
  ruff check .
  echo "  -> shellcheck"
  mapfile -t sh_files < <(git ls-files '*.sh' '.githooks/*')
  if (( ${#sh_files[@]} > 0 )); then
    shellcheck "${sh_files[@]}"
  fi
  echo "  -> statix check ."
  statix check .
  echo "  -> mypy (scripts, watchdogs, ai-mem, hermes plugins)"
  mypy --config-file mypy.ini scripts modules/watchdogs modules/ai-mem
  local repo_root pdir
  repo_root="$(pwd)"
  for pdir in modules/hermes/plugins/*; do
    [ -d "$pdir" ] || continue
    if [ "$(basename "$pdir")" = "advanced-delegation" ]; then
      continue
    fi
    (cd "$pdir" && mypy --config-file "$repo_root/mypy.ini" .)
  done
}
if command -v ruff >/dev/null 2>&1 && command -v shellcheck >/dev/null 2>&1 && command -v statix >/dev/null 2>&1 && command -v mypy >/dev/null 2>&1; then
  run_static_linters
elif [ "${SKIP_NIX_EVAL:-0}" = "1" ]; then
  echo "SKIP: static linters (ruff, shellcheck, statix, mypy) skipped under SKIP_NIX_EVAL=1 (run full ./scripts/check.sh or nix develop --command ./scripts/check.sh)"
else
  if ! command -v nix >/dev/null 2>&1; then
    echo "FAIL: ruff/shellcheck/statix/mypy not on PATH and nix is unavailable to enter devShell" >&2
    exit 1
  fi
  export -f run_static_linters
  nix develop --command bash -euo pipefail -c 'run_static_linters'
fi

echo "[13/14] Running unit, plugin, & harness eval suites..."
PYTEST_SUITES=(
  modules/hermes/plugins/dispatch-envelope-gate
  modules/hermes/plugins/advanced-delegation
  modules/hermes/plugins/local-supermemory
  modules/hermes/plugins/context-breaker
  tests
)
run_pytest_suites() {
  local suite
  for suite in "$@"; do
    echo "  -> pytest $suite"
    PYTHONDONTWRITEBYTECODE=1 \
      PYTHONPATH="${HERMES_AGENT_SRC}${PYTHONPATH:+:$PYTHONPATH}" \
      python3 -m pytest -p no:cacheprovider -q "$suite"
  done
}
if python3 -c "import pytest" >/dev/null 2>&1 && [ -n "${HERMES_AGENT_SRC:-}" ] && [ -d "$HERMES_AGENT_SRC" ]; then
  run_pytest_suites "${PYTEST_SUITES[@]}"
elif [ "${SKIP_NIX_EVAL:-0}" = "1" ]; then
  python3 -m unittest discover -s modules/hermes/plugins/context-breaker/tests -p 'test_*.py' -q
  python3 -m unittest discover -s tests -p 'test_*.py' -q
  echo "SKIP: full 4-plugin pytest suite skipped under SKIP_NIX_EVAL=1 (run full ./scripts/check.sh or nix develop --command ./scripts/check.sh)"
else
  if ! command -v nix >/dev/null 2>&1; then
    echo "FAIL: pytest + HERMES_AGENT_SRC not active and nix is unavailable to enter devShell" >&2
    exit 1
  fi
  export -f run_pytest_suites
  # shellcheck disable=SC2016
  nix develop --command bash -euo pipefail -c '
    test -n "${HERMES_AGENT_SRC:-}" && test -d "$HERMES_AGENT_SRC"
    run_pytest_suites "$@"
  ' _ "${PYTEST_SUITES[@]}"
fi

echo "[14/14] Evaluating aarch64-linux Pi configuration and NixOS invariants..."
if [ "${SKIP_NIX_EVAL:-0}" = "1" ]; then
  echo "SKIP: nix eval skipped via SKIP_NIX_EVAL=1"
else
  # shellcheck disable=SC2016
  NIX_EVAL_JSON="$(nix eval --json .#nixosConfigurations.pi.config --apply 'cfg: {
    toplevel = cfg.system.build.toplevel.drvPath;
    trustedUsers = cfg.nix.settings.trusted-users;
    nixLd = cfg.programs.nix-ld.enable;
    sambaOpenFirewall = cfg.services.samba.openFirewall;
    kernelParams = cfg.boot.kernelParams;
    supermemoryTimeoutStop = cfg.systemd.services.supermemory.serviceConfig.TimeoutStopSec;
    rtlDefaultDeps = cfg.systemd.services.rtl9210-usb-reset.unitConfig.DefaultDependencies;
    hermesUser = cfg.users.users.hermes.isSystemUser;
    hermesGatewayUser = cfg.systemd.services.hermes-gateway.serviceConfig.User;
    hermesDashboardUser = cfg.systemd.services.hermes-dashboard.serviceConfig.User;
    hermesGatewayNoNewPrivs = cfg.systemd.services.hermes-gateway.serviceConfig.NoNewPrivileges;
    hermesDashboardNoNewPrivs = cfg.systemd.services.hermes-dashboard.serviceConfig.NoNewPrivileges;
    hermesGatewayUMask = cfg.systemd.services.hermes-gateway.serviceConfig.UMask;
    hermesDashboardUMask = cfg.systemd.services.hermes-dashboard.serviceConfig.UMask;
    hermesGatewayProtectSystem = cfg.systemd.services.hermes-gateway.serviceConfig.ProtectSystem;
    hermesDashboardProtectSystem = cfg.systemd.services.hermes-dashboard.serviceConfig.ProtectSystem;
    hermesGatewayProtectHome = cfg.systemd.services.hermes-gateway.serviceConfig.ProtectHome;
    hermesDashboardProtectHome = cfg.systemd.services.hermes-dashboard.serviceConfig.ProtectHome;
    hermesGatewayPrivateTmp = cfg.systemd.services.hermes-gateway.serviceConfig.PrivateTmp;
    hermesDashboardPrivateTmp = cfg.systemd.services.hermes-dashboard.serviceConfig.PrivateTmp;
    hermesGatewayReadWritePaths = cfg.systemd.services.hermes-gateway.serviceConfig.ReadWritePaths;
    hermesDashboardReadWritePaths = cfg.systemd.services.hermes-dashboard.serviceConfig.ReadWritePaths;
    hermesGatewayReadOnlyPaths = cfg.systemd.services.hermes-gateway.serviceConfig.ReadOnlyPaths;
    hermesDashboardReadOnlyPaths = cfg.systemd.services.hermes-dashboard.serviceConfig.ReadOnlyPaths;
    hermesGatewayEnvFiles = cfg.systemd.services.hermes-gateway.serviceConfig.EnvironmentFile;
    hermesDashboardEnvFiles = cfg.systemd.services.hermes-dashboard.serviceConfig.EnvironmentFile;
    hermesSupermemoryEnvOwner = cfg.sops.templates."hermes-supermemory.env".owner;
    hermesSupermemoryEnvGroup = cfg.sops.templates."hermes-supermemory.env".group;
    hermesSupermemoryEnvMode = cfg.sops.templates."hermes-supermemory.env".mode;
    hermesGatewayAfter = cfg.systemd.services.hermes-gateway.after;
    hermesDashboardAfter = cfg.systemd.services.hermes-dashboard.after;
    watchdogOnFailure = cfg.systemd.services.hermes-watchdog.unitConfig.OnFailure;
    snapshotUser = cfg.systemd.services.hermes-state-snapshot.serviceConfig.User;
    snapshotGroup = cfg.systemd.services.hermes-state-snapshot.serviceConfig.Group;
    snapshotUMask = cfg.systemd.services.hermes-state-snapshot.serviceConfig.UMask;
    snapshotNoNewPrivs = cfg.systemd.services.hermes-state-snapshot.serviceConfig.NoNewPrivileges;
    snapshotOnFailure = cfg.systemd.services.hermes-state-snapshot.unitConfig.OnFailure;
    snapshotPathWantedBy = cfg.systemd.paths.hermes-state-snapshot.wantedBy;
    snapshotPathChanged = cfg.systemd.paths.hermes-state-snapshot.pathConfig.PathChanged;
    snapshotPathUnit = cfg.systemd.paths.hermes-state-snapshot.pathConfig.Unit;
    snapshotPathTriggerInterval = cfg.systemd.paths.hermes-state-snapshot.pathConfig.TriggerLimitIntervalSec;
    snapshotPathTriggerBurst = cfg.systemd.paths.hermes-state-snapshot.pathConfig.TriggerLimitBurst;
    snapshotTimerWantedBy = cfg.systemd.timers.hermes-state-snapshot.wantedBy;
    snapshotTimerUnit = cfg.systemd.timers.hermes-state-snapshot.timerConfig.Unit;
    spendBreakerUser = cfg.systemd.services.api-spend-breaker.serviceConfig.User;
    spendBreakerGroup = cfg.systemd.services.api-spend-breaker.serviceConfig.Group;
    spendBreakerUMask = cfg.systemd.services.api-spend-breaker.serviceConfig.UMask;
    spendBreakerNoNewPrivs = cfg.systemd.services.api-spend-breaker.serviceConfig.NoNewPrivileges;
    spendBreakerOnFailure = cfg.systemd.services.api-spend-breaker.unitConfig.OnFailure;
    spendBreakerCreds = cfg.systemd.services.api-spend-breaker.serviceConfig.LoadCredential;
    traceEvalUser = cfg.systemd.services.hermes-trace-eval.serviceConfig.User;
    traceEvalGroup = cfg.systemd.services.hermes-trace-eval.serviceConfig.Group;
    traceEvalUMask = cfg.systemd.services.hermes-trace-eval.serviceConfig.UMask;
    traceEvalNoNewPrivs = cfg.systemd.services.hermes-trace-eval.serviceConfig.NoNewPrivileges;
    traceEvalProtectSystem = cfg.systemd.services.hermes-trace-eval.serviceConfig.ProtectSystem;
    traceEvalProtectHome = cfg.systemd.services.hermes-trace-eval.serviceConfig.ProtectHome;
    traceEvalPrivateTmp = cfg.systemd.services.hermes-trace-eval.serviceConfig.PrivateTmp;
    traceEvalReadWritePaths = cfg.systemd.services.hermes-trace-eval.serviceConfig.ReadWritePaths;
    traceEvalOnFailure = cfg.systemd.services.hermes-trace-eval.unitConfig.OnFailure;
    traceEvalExecStart = cfg.systemd.services.hermes-trace-eval.serviceConfig.ExecStart;
    traceEvalTimerWantedBy = cfg.systemd.timers.hermes-trace-eval.wantedBy;
    traceEvalTimerUnit = cfg.systemd.timers.hermes-trace-eval.timerConfig.Unit;
    smMachineIdOwner = cfg.sops.secrets.supermemory_legacy_machine_id.owner;
    wakePcGroup = cfg.sops.templates."wake-pc.env".group;
    wakePcMode = cfg.sops.templates."wake-pc.env".mode;
    hermesHomePermsPath = cfg.systemd.paths.hermes-home-perms.pathConfig.PathChanged;
    hasHermesSharedSync = cfg.systemd.services ? hermes-shared-sync;
    commsSandbox = builtins.listToAttrs (map (name: {
      inherit name;
      value = {
        protectSystem = cfg.systemd.services.${name}.serviceConfig.ProtectSystem;
        protectHome = cfg.systemd.services.${name}.serviceConfig.ProtectHome;
        privateTmp = cfg.systemd.services.${name}.serviceConfig.PrivateTmp;
        privateDevices = cfg.systemd.services.${name}.serviceConfig.PrivateDevices;
        noNewPrivileges = cfg.systemd.services.${name}.serviceConfig.NoNewPrivileges;
        protectKernelTunables = cfg.systemd.services.${name}.serviceConfig.ProtectKernelTunables;
        protectKernelModules = cfg.systemd.services.${name}.serviceConfig.ProtectKernelModules;
        protectControlGroups = cfg.systemd.services.${name}.serviceConfig.ProtectControlGroups;
        lockPersonality = cfg.systemd.services.${name}.serviceConfig.LockPersonality;
        restrictSUIDSGID = cfg.systemd.services.${name}.serviceConfig.RestrictSUIDSGID;
        readWritePaths = cfg.systemd.services.${name}.serviceConfig.ReadWritePaths;
        environment = cfg.systemd.services.${name}.serviceConfig.Environment or [];
      };
    }) [
      "whatsapp-spike-listener"
      "digest-board"
      "jobsearch-serve"
      "resume-drive-sync"
      "hermes-shared-sync"
    ]);
    tmpfilesRules = cfg.systemd.tmpfiles.rules;
  }')"
  python3 - "$NIX_EVAL_JSON" <<'PY'
import json
import sys

cfg = json.loads(sys.argv[1])
assert isinstance(cfg["toplevel"], str) and cfg["toplevel"].startswith("/nix/store/"), "invalid toplevel drvPath"
assert "root" in cfg["trustedUsers"] and "@wheel" in cfg["trustedUsers"], f"trustedUsers={cfg['trustedUsers']}"
assert cfg["nixLd"] is True, "programs.nix-ld.enable must be true"
assert cfg["sambaOpenFirewall"] is False, "services.samba.openFirewall must be false"
assert "usb-storage.quirks=0bda:9210:u" in cfg["kernelParams"], "missing RTL9210 UAS quirk"
assert cfg["supermemoryTimeoutStop"] == 60, f"supermemory TimeoutStopSec={cfg['supermemoryTimeoutStop']}"
assert cfg["rtlDefaultDeps"] is False, "rtl9210-usb-reset DefaultDependencies must be false"
assert cfg["hermesUser"] is True, "users.users.hermes must be a system user"
assert cfg["hermesGatewayUser"] == "hermes", f"hermes-gateway User={cfg['hermesGatewayUser']}"
assert cfg["hermesDashboardUser"] == "hermes", f"hermes-dashboard User={cfg['hermesDashboardUser']}"
assert cfg["hermesGatewayNoNewPrivs"] is True, "hermes-gateway NoNewPrivileges must be true"
assert cfg["hermesDashboardNoNewPrivs"] is True, "hermes-dashboard NoNewPrivileges must be true"
assert cfg["hermesGatewayUMask"] == "0027", f"hermes-gateway UMask={cfg['hermesGatewayUMask']}"
assert cfg["hermesDashboardUMask"] == "0027", f"hermes-dashboard UMask={cfg['hermesDashboardUMask']}"
# D-24: kernel-level systemd mount-namespace sandboxing & non-/home EnvironmentFile
for svc in ("Gateway", "Dashboard"):
    assert cfg[f"hermes{svc}ProtectSystem"] == "strict", f"hermes-{svc.lower()} ProtectSystem must be strict"
    assert cfg[f"hermes{svc}ProtectHome"] is True, f"hermes-{svc.lower()} ProtectHome must be true"
    assert cfg[f"hermes{svc}PrivateTmp"] is True, f"hermes-{svc.lower()} PrivateTmp must be true"
    assert cfg[f"hermes{svc}ReadWritePaths"] == ["/var/lib/hermes"], (
        f"hermes-{svc.lower()} ReadWritePaths={cfg[f'hermes{svc}ReadWritePaths']}"
    )
    assert cfg[f"hermes{svc}ReadOnlyPaths"] == [
        "/var/lib/hermes-shared",
        "/etc/host-manifest.md",
    ], f"hermes-{svc.lower()} ReadOnlyPaths={cfg[f'hermes{svc}ReadOnlyPaths']}"
    assert not any(p.lstrip("-").startswith("/home/") for p in cfg[f"hermes{svc}EnvFiles"]), (
        f"hermes-{svc.lower()} EnvironmentFile must not reference /home/: {cfg[f'hermes{svc}EnvFiles']}"
    )
assert (
    cfg["hermesSupermemoryEnvOwner"] == "root"
    and cfg["hermesSupermemoryEnvGroup"] == "root"
    and cfg["hermesSupermemoryEnvMode"] == "0400"
), (
    f"hermes-supermemory.env owner/group/mode="
    f"{cfg['hermesSupermemoryEnvOwner']}:{cfg['hermesSupermemoryEnvGroup']} {cfg['hermesSupermemoryEnvMode']}"
)
assert "supermemory.service" in cfg["hermesGatewayAfter"], "hermes-gateway must order after supermemory.service"
assert "supermemory.service" in cfg["hermesDashboardAfter"], "hermes-dashboard must order after supermemory.service"
assert "watchdog-alert@%n.service" in cfg["watchdogOnFailure"], "hermes-watchdog missing OnFailure watchdog-alert"
assert cfg["snapshotUser"] == "hermes", f"hermes-state-snapshot User={cfg['snapshotUser']}"
assert cfg["snapshotGroup"] == "hermes", f"hermes-state-snapshot Group={cfg['snapshotGroup']}"
assert cfg["snapshotUMask"] == "0027", f"hermes-state-snapshot UMask={cfg['snapshotUMask']}"
assert cfg["snapshotNoNewPrivs"] is True, "hermes-state-snapshot NoNewPrivileges must be true"
assert "watchdog-alert@%n.service" in cfg["snapshotOnFailure"], "hermes-state-snapshot missing OnFailure watchdog-alert"
assert "multi-user.target" in cfg["snapshotPathWantedBy"], "hermes-state-snapshot.path must be wantedBy multi-user.target"
assert cfg["snapshotPathChanged"] == "/var/lib/hermes/skills-mutable", f"hermes-state-snapshot.path PathChanged={cfg['snapshotPathChanged']}"
assert cfg["snapshotPathUnit"] == "hermes-state-snapshot.service", f"hermes-state-snapshot.path Unit={cfg['snapshotPathUnit']}"
assert cfg["snapshotPathTriggerInterval"] == "30s", f"hermes-state-snapshot.path TriggerLimitIntervalSec={cfg['snapshotPathTriggerInterval']}"
assert cfg["snapshotPathTriggerBurst"] == 3, f"hermes-state-snapshot.path TriggerLimitBurst={cfg['snapshotPathTriggerBurst']}"
assert "timers.target" in cfg["snapshotTimerWantedBy"], "hermes-state-snapshot.timer must be wantedBy timers.target"
assert cfg["snapshotTimerUnit"] == "hermes-state-snapshot.service", f"hermes-state-snapshot.timer Unit={cfg['snapshotTimerUnit']}"
assert cfg["spendBreakerUser"] == "hermes", f"api-spend-breaker User={cfg['spendBreakerUser']}"
assert cfg["spendBreakerGroup"] == "hermes", f"api-spend-breaker Group={cfg['spendBreakerGroup']}"
assert cfg["spendBreakerUMask"] == "0027", f"api-spend-breaker UMask={cfg['spendBreakerUMask']}"
assert cfg["spendBreakerNoNewPrivs"] is True, "api-spend-breaker NoNewPrivileges must be true"
assert "watchdog-alert@%n.service" in cfg["spendBreakerOnFailure"], "api-spend-breaker missing OnFailure watchdog-alert"
assert any(c.startswith("telegram_chat_id:") for c in cfg["spendBreakerCreds"]), "api-spend-breaker missing telegram_chat_id LoadCredential"
assert any(c.startswith("supermemory_openai_api_key:") for c in cfg["spendBreakerCreds"]), "api-spend-breaker missing supermemory_openai_api_key LoadCredential"
assert cfg["traceEvalUser"] == "hermes", f"hermes-trace-eval User={cfg['traceEvalUser']}"
assert cfg["traceEvalGroup"] == "hermes", f"hermes-trace-eval Group={cfg['traceEvalGroup']}"
assert cfg["traceEvalUMask"] == "0027", f"hermes-trace-eval UMask={cfg['traceEvalUMask']}"
assert cfg["traceEvalNoNewPrivs"] is True, "hermes-trace-eval NoNewPrivileges must be true"
assert cfg["traceEvalProtectSystem"] == "strict", "hermes-trace-eval ProtectSystem must be strict"
assert cfg["traceEvalProtectHome"] is True, "hermes-trace-eval ProtectHome must be true"
assert cfg["traceEvalPrivateTmp"] is True, "hermes-trace-eval PrivateTmp must be true"
assert cfg["traceEvalReadWritePaths"] == ["/var/lib/hermes"], f"hermes-trace-eval ReadWritePaths={cfg['traceEvalReadWritePaths']}"
assert "watchdog-alert@%n.service" in cfg["traceEvalOnFailure"], "hermes-trace-eval missing OnFailure watchdog-alert"
for arg in ("--require-traces", "--strict", "--since-hours 24", "--state-db /var/lib/hermes/state.db", "--output-dir /var/lib/hermes/state/eval-scorecards"):
    assert arg in cfg["traceEvalExecStart"], f"hermes-trace-eval ExecStart missing {arg}: {cfg['traceEvalExecStart']}"
assert "timers.target" in cfg["traceEvalTimerWantedBy"], "hermes-trace-eval.timer must be wantedBy timers.target"
assert cfg["traceEvalTimerUnit"] == "hermes-trace-eval.service", f"hermes-trace-eval.timer Unit={cfg['traceEvalTimerUnit']}"
assert cfg["smMachineIdOwner"] == "aimem", f"smMachineIdOwner={cfg['smMachineIdOwner']}"
assert cfg["wakePcGroup"] == "hermes" and cfg["wakePcMode"] == "0440", "wake-pc.env must be group hermes mode 0440"
assert cfg["hermesHomePermsPath"] == "/var/lib/hermes", "hermes-home-perms must watch /var/lib/hermes"
assert cfg["hasHermesSharedSync"] is True, "hermes-shared-sync service missing"

# D-34 / D-42 (Issue #81, Issue #6): systemd sandboxing & UID isolation for modules/comms.nix
COMMS_SANDBOX_RW_PATHS = {
    "whatsapp-spike-listener": ["/var/lib/comms/whatsapp-spike"],
    "digest-board": ["/var/lib/comms/digest-board", "/var/lib/hermes/scripts", "/var/lib/hermes/state"],
    "jobsearch-serve": ["/var/lib/jobsearch/jobsearch", "/var/lib/jobsearch/.cache/Tectonic"],
    "resume-drive-sync": ["/var/lib/ai-memory"],
    "hermes-shared-sync": ["/var/lib/hermes-shared"],
}
for unit, rw in COMMS_SANDBOX_RW_PATHS.items():
    c = cfg["commsSandbox"][unit]
    assert c["protectSystem"] == "strict", f"{unit} ProtectSystem must be strict"
    if unit == "hermes-shared-sync":
        assert c["protectHome"] == "read-only", f"{unit} ProtectHome must be read-only (D-42 bridge exception)"
    else:
        assert c["protectHome"] is True, f"{unit} ProtectHome must be true (D-42 isolated service user)"
    assert c["privateTmp"] is True, f"{unit} PrivateTmp must be true"
    assert c["privateDevices"] is True, f"{unit} PrivateDevices must be true"
    assert c["noNewPrivileges"] is True, f"{unit} NoNewPrivileges must be true"
    assert c["protectKernelTunables"] is True, f"{unit} ProtectKernelTunables must be true"
    assert c["protectKernelModules"] is True, f"{unit} ProtectKernelModules must be true"
    assert c["protectControlGroups"] is True, f"{unit} ProtectControlGroups must be true"
    assert c["lockPersonality"] is True, f"{unit} LockPersonality must be true"
    assert c["restrictSUIDSGID"] is True, f"{unit} RestrictSUIDSGID must be true"
    assert c["readWritePaths"] == rw, f"{unit} ReadWritePaths={c['readWritePaths']}"
# D-06 invariants intact on hardened comms units
assert "WHATSAPP_READ_ONLY=1" in cfg["commsSandbox"]["whatsapp-spike-listener"]["environment"]
assert "ARM_READ_ONLY_GUARD=1" in cfg["commsSandbox"]["whatsapp-spike-listener"]["environment"]
assert "GMAIL_MODE=draft-only" in cfg["commsSandbox"]["digest-board"]["environment"]
assert "WHATSAPP_READ_ONLY=1" in cfg["commsSandbox"]["digest-board"]["environment"]

rules = cfg["tmpfilesRules"]
for exact in (
    "d /var/lib/hermes/state/tasks 0750 hermes hermes 14d",
    "d /var/lib/hermes/state/eval-scorecards 0750 hermes hermes 30d",
    "z /var/lib/hermes 0750 hermes hermes -",
    "e /var/lib/hermes/cache/pruned 0750 hermes hermes 2d",
    "e /var/lib/hermes/cache/terminal-output 0750 hermes hermes 2d",
):
    assert exact in rules, f"missing tmpfiles rule: {exact}"
for prefix in ("L+ /var/lib/hermes/.ignore ", "L+ /var/lib/hermes/.managed "):
    assert any(r.startswith(prefix) for r in rules), f"missing tmpfiles rule prefix: {prefix}"
PY
fi

# sops-recipient-parity: ensure secrets/pi.yaml retains every age recipient declared in .sops.yaml
if [ -f .sops.yaml ] && [ -f secrets/pi.yaml ]; then
  echo "[ratchet] Checking secrets/pi.yaml retains all .sops.yaml age recipients..."
  while IFS= read -r r; do
    if ! grep -q "$r" secrets/pi.yaml; then
      echo "ERROR: age recipient $r from .sops.yaml is missing from secrets/pi.yaml" >&2
      exit 1
    fi
  done < <(grep -oE 'age1[0-9a-z]+' .sops.yaml | sort -u)
fi

echo "[ratchet] Checking Python syntax (py_compile) across tracked .py files..."
mapfile -t py_files < <(git ls-files '*.py')
if (( ${#py_files[@]} > 0 )); then
  python3 -m py_compile "${py_files[@]}"
fi


# [net-id-guard]
echo "[net-id-guard] Checking tracked files for hardcoded MAC addresses and private/Tailscale IPs..."
NET_LEAKS="$(git grep -n -I -E '([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}|100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]+\.[0-9]+|192\.168\.[0-9]+\.[0-9]+' \
  -- . ':!secrets/' ':!scripts/check.sh' ':!*.lock' \
  | grep -v 'allow-net-id' | grep -v '100\.64\.0\.0/10' || true)"
if [[ -n "$NET_LEAKS" ]]; then
  echo "FAIL (net-id-guard): Hardcoded MAC or private/Tailscale IP detected in tracked files:" >&2
  echo "$NET_LEAKS" >&2
  echo "Move network identifiers into secrets/pi.yaml (sops-nix) or annotate intentional lines with '# allow-net-id'." >&2
  exit 1
fi

# [ratchet D-14] local-supermemory native list tool + no stale sm-search in Hermes prompts
if ! grep -q 'TOOL_LIST = "supermemory_list"' modules/hermes/plugins/local-supermemory/provider.py; then
  echo "FAIL (D-14): modules/hermes/plugins/local-supermemory/provider.py must expose supermemory_list" >&2
  exit 1
fi
if grep -q 'sm-search' modules/hermes/SOUL.md skills-core/supermemory/SKILL.md; then
  echo "FAIL (D-14): Remove stale sm-search CLI references from SOUL.md and skills-core/supermemory/SKILL.md (use native plugin tools)" >&2
  exit 1
fi

# [ratchet D-15] wake-pc read-only --status mode + hermes group access
if ! grep -q -- '--status' modules/wol.nix; then
  echo "FAIL (D-15): modules/wol.nix must support read-only wake-pc --status" >&2
  exit 1
fi
if ! awk '/sops\.templates\."wake-pc\.env" = \{/,/\};/' modules/wol.nix | grep -q 'group = "hermes";'; then
  echo "FAIL (D-15): sops.templates.\"wake-pc.env\" must set group = \"hermes\" so Hermes can run wake-pc under NoNewPrivileges" >&2
  exit 1
fi
if ! awk '/sops\.templates\."wake-pc\.env" = \{/,/\};/' modules/wol.nix | grep -q 'mode = "0440";'; then
  echo "FAIL (D-15): sops.templates.\"wake-pc.env\" must set mode = \"0440\"" >&2
  exit 1
fi

# [ratchet D-16] RTL9210/VIA hub no-autosuspend udev rules, UAS quirk, Hermes->Supermemory ordering, watchdog OnFailure alert
if ! grep -q 'ATTR{idVendor}=="2109".*ATTR{idProduct}=="3431".*ATTR{power/control}="on"' hosts/pi/configuration.nix; then
  echo "FAIL (D-16): hosts/pi/configuration.nix missing VIA VL805 hub (2109:3431) no-autosuspend udev rule" >&2
  exit 1
fi
if ! grep -q 'ATTR{idVendor}=="0bda".*ATTR{idProduct}=="9210".*ATTR{power/control}="on"' hosts/pi/configuration.nix; then
  echo "FAIL (D-16): hosts/pi/configuration.nix missing RTL9210 (0bda:9210) no-autosuspend udev rule" >&2
  exit 1
fi
if ! grep -q 'usb-storage.quirks=0bda:9210:u' hosts/pi/configuration.nix; then
  echo "FAIL (D-16): hosts/pi/configuration.nix missing usb-storage.quirks=0bda:9210:u in boot.kernelParams" >&2
  exit 1
fi
if [ "$(grep -cE 'after = \[ "network-online\.target" ("tailscaled\.service" )?"hermes-skills-mutable-init\.service" "supermemory\.service" \];' modules/hermes.nix)" -lt 2 ]; then
  echo "FAIL (D-16): hermes-gateway and hermes-dashboard must order after supermemory.service" >&2
  exit 1
fi
if ! grep -q 'OnFailure = \[ "watchdog-alert@%n.service" \];' modules/watchdogs.nix || ! grep -q 'systemd.services."watchdog-alert@"' modules/watchdogs.nix; then
  echo "FAIL (D-16): modules/watchdogs.nix must define watchdog-alert@ and wire OnFailure on hermes-watchdog" >&2
  exit 1
fi

# [ratchet D-17] Supermemory graceful stop timeout >= 60s to avoid SIGKILL mid-PGlite-flush
if ! awk '/systemd\.services\.supermemory = \{/,/systemd\.services\.ai-mem-ingest = \{/' modules/memory.nix | grep -q 'TimeoutStopSec = 60;'; then
  echo "FAIL (D-17): modules/memory.nix must set TimeoutStopSec = 60 on supermemory.service" >&2
  exit 1
fi

# [ratchet D-18] Supermemory /v3/search chunk fallback + ai-mem-ingest 2.4KB chunking & failed-doc detection
if ! grep -q '/v3/search' modules/hermes/plugins/local-supermemory/provider.py || ! grep -q '/v3/search' modules/memory.nix; then
  echo "FAIL (D-18): local-supermemory/provider.py and modules/memory.nix (sm-search) must support /v3/search chunk fallback" >&2
  exit 1
fi
if ! grep -q 'MAX_DOC_BYTES' modules/ai-mem/ai-mem-ingest.py || ! grep -q 'check_failed_supermemory_docs' modules/ai-mem/ai-mem-ingest.py; then
  echo "FAIL (D-18): modules/ai-mem/ai-mem-ingest.py must enforce MAX_DOC_BYTES chunking and check_failed_supermemory_docs" >&2
  exit 1
fi

# [ratchet D-19] Exclude/purge Hermes cache & logs from search_files and short-circuit Supermemory outages
if ! grep -q 'L+ /var/lib/hermes/\.ignore' modules/hermes.nix \
  || ! grep -q 'e /var/lib/hermes/cache/pruned' modules/hermes.nix \
  || ! grep -q 'e /var/lib/hermes/cache/terminal-output' modules/hermes.nix; then
  echo "FAIL (D-19): modules/hermes.nix must declare /var/lib/hermes/.ignore and tmpfiles age-out rules for cache/pruned and cache/terminal-output" >&2
  exit 1
fi
if ! grep -q 'Connection refused' modules/hermes/SOUL.md \
  || ! grep -q 'Connection refused' skills-core/supermemory/SKILL.md; then
  echo "FAIL (D-19): SOUL.md and skills-core/supermemory/SKILL.md must document the Supermemory Connection refused short-circuit rule" >&2
  exit 1
fi

# [ratchet D-20] Shared read-only boundary, 0750 /var/lib/hermes mode, no bare ~/ in SOUL.md, loud PermissionError
# shellcheck disable=SC2088
if grep -qE '~/' modules/hermes/SOUL.md; then
  echo "FAIL (D-20): modules/hermes/SOUL.md must not contain bare ~/ paths" >&2
  exit 1
fi
if ! grep -q 'z /var/lib/hermes 0750 hermes hermes' modules/hermes.nix \
  || ! grep -q 'UMask = "0027";' modules/hermes.nix \
  || ! grep -q 'HERMES_MANAGED=nixos' modules/hermes.nix \
  || ! grep -q 'HERMES_HOME_MODE=0750' modules/hermes.nix \
  || ! grep -q 'L+ /var/lib/hermes/\.managed' modules/hermes.nix \
  || ! grep -q 'systemd\.paths\.hermes-home-perms' modules/hermes.nix \
  || ! grep -q 'systemd\.services\.hermes-shared-sync' modules/comms.nix; then
  echo "FAIL (D-20): modules/hermes.nix must enforce 0750 mode via tmpfiles z, UMask 0027, HERMES_MANAGED=nixos, HERMES_HOME_MODE=0750, .managed marker, and hermes-home-perms.path, and modules/comms.nix must define hermes-shared-sync" >&2
  exit 1
fi
if ! grep -q 'PermissionError' modules/ai-mem/ai-mem-repo-sync-drive.py; then
  echo "FAIL (D-20): modules/ai-mem/ai-mem-repo-sync-drive.py must fail loudly on PermissionError" >&2
  exit 1
fi

# [ratchet D-21] Layer 1-4 harness evals, context-breaker + ai-mem tests, and task checkpoints
for req in \
  scripts/eval-hermes-traces.py \
  modules/hermes/plugins/context-breaker/tests/test_context_breaker.py \
  tests/test_ai_mem.py \
  tests/test_harness_evals.py; do
  if [ ! -f "$req" ]; then
    echo "FAIL (D-21): Missing required harness artifact: $req" >&2
    exit 1
  fi
done
if ! grep -q '/var/lib/hermes/state/tasks/' modules/hermes/SOUL.md; then
  echo "FAIL (D-21): modules/hermes/SOUL.md must document /var/lib/hermes/state/tasks/ checkpoints" >&2
  exit 1
fi

# [ratchet D-22] hermes-state-snapshot hermes ownership, pre-commit skill lint, & 30d archive cap
for req in \
  modules/watchdogs/hermes-state-snapshot.py \
  tests/test_skills_snapshot.py; do
  if [ ! -f "$req" ]; then
    echo "FAIL (D-22): Missing required skills-snapshot artifact: $req" >&2
    exit 1
  fi
done
if ! grep -q 'hermes-state-snapshot.py' modules/watchdogs.nix; then
  echo "FAIL (D-22): modules/watchdogs.nix must run hermes-state-snapshot.py" >&2
  exit 1
fi

# [ratchet D-23] api-spend-breaker closed loop (hermes perms, ingestion, alerts, runtime enforcement)
for req in \
  modules/watchdogs/api-spend-breaker.py \
  tests/test_spend_breaker.py; do
  if [ ! -f "$req" ]; then
    echo "FAIL (D-23): Missing required spend-breaker artifact: $req" >&2
    exit 1
  fi
done
if ! grep -q 'api-spend-breaker.py' modules/watchdogs.nix; then
  echo "FAIL (D-23): modules/watchdogs.nix must run api-spend-breaker.py" >&2
  exit 1
fi
if ! grep -q 'spend-breaker-mode' modules/hermes/plugins/context-breaker/__init__.py \
  || ! grep -q 'spend-breaker-mode' modules/hermes/plugins/dispatch-envelope-gate/gate.py; then
  echo "FAIL (D-23): context-breaker and dispatch-envelope-gate must enforce spend-breaker-mode" >&2
  exit 1
fi

# [ratchet D-25] eval-hermes-traces SQLite state.db + empty-scan guard + daily systemd timer
for flag in '--require-traces' '--state-db' '--output-dir' '--since-hours'; do
  if ! grep -q -- "$flag" scripts/eval-hermes-traces.py; then
    echo "FAIL (D-25): scripts/eval-hermes-traces.py missing required flag: $flag" >&2
    exit 1
  fi
done
if ! grep -q 'eval-hermes-traces.py' modules/watchdogs.nix \
  || ! grep -q 'hermes-trace-eval' modules/watchdogs.nix; then
  echo "FAIL (D-25): modules/watchdogs.nix must package eval-hermes-traces.py and schedule hermes-trace-eval" >&2
  exit 1
fi

# [ratchet D-26] Automated PR cross-file diff review gate & tests
if [ ! -x scripts/review-diff.sh ] || [ ! -f tests/test_review_diff.py ]; then
  echo "FAIL (D-26): scripts/review-diff.sh (executable) and tests/test_review_diff.py are required" >&2
  exit 1
fi
if ! grep -q 'scripts/review-diff.sh' .github/workflows/ci.yml; then
  echo "FAIL (D-26): .github/workflows/ci.yml must invoke scripts/review-diff.sh on pull_request" >&2
  exit 1
fi
./scripts/review-diff.sh --base HEAD >/dev/null

# [ratchet D-27] Golden behavioral replay benchmark schema & offline dry-run gate
for req in \
  tests/golden_cases.json \
  scripts/bench-hermes-golden.py \
  tests/test_bench_golden.py; do
  if [ ! -f "$req" ]; then
    echo "FAIL (D-27): Missing required golden benchmark artifact: $req" >&2
    exit 1
  fi
done
python3 scripts/bench-hermes-golden.py --dry-run --strict >/dev/null

# [ratchet D-28] context-breaker session-start task checkpoint section
if ! grep -q 'TASK_CHECKPOINTS_SECTION_ID' modules/hermes/plugins/context-breaker/__init__.py \
  || ! grep -q 'register_system_prompt_section' modules/hermes/plugins/context-breaker/__init__.py; then
  echo "FAIL (D-28): context-breaker must register active-task-checkpoints via register_system_prompt_section" >&2
  exit 1
fi

# [ratchet D-29 / D-33] Static linters (ruff, shellcheck, statix, mypy) configured and wired into devShell, check.sh, & CI
for req in ruff.toml statix.toml mypy.ini; do
  if [ ! -f "$req" ]; then
    echo "FAIL (D-29/D-33): Missing required linter config: $req" >&2
    exit 1
  fi
done
for tool in ruff shellcheck statix mypy; do
  if ! grep -q "$tool" flake.nix || ! grep -q "$tool" .github/workflows/ci.yml; then
    echo "FAIL (D-29/D-33): $tool must be declared in flake.nix devShell and wired in .github/workflows/ci.yml" >&2
    exit 1
  fi
done

# [ratchet D-30] Automated read-only fresh-context semantic PR diff review
for pat in '--semantic' '--allow-missing-credentials' 'CHANGES_REQUESTED'; do
  if ! grep -q -- "$pat" scripts/review-diff.sh; then
    echo "FAIL (D-30): scripts/review-diff.sh missing required semantic review feature: $pat" >&2
    exit 1
  fi
done
if ! grep -q -- '--semantic --allow-missing-credentials' .github/workflows/ci.yml; then
  echo "FAIL (D-30): .github/workflows/ci.yml must wire scripts/review-diff.sh --semantic --allow-missing-credentials on pull_request" >&2
  exit 1
fi

# [ratchet Issue #63] WSL2/PC Pi web UI smoke script & dry-run check (zero browser pkgs in Pi NixOS closure)
if [ ! -f scripts/verify-pi-ui.py ] || [ ! -f tests/test_verify_pi_ui.py ]; then
  echo "FAIL (Issue #63): scripts/verify-pi-ui.py and tests/test_verify_pi_ui.py are required" >&2
  exit 1
fi
if git grep -qE 'playwright|chromium|google-chrome|puppeteer' -- hosts/pi/configuration.nix modules/; then
  echo "FAIL (Issue #63): Browser binaries/automation packages must not be added to Pi NixOS modules (D-01)" >&2
  exit 1
fi
PI_UI_HOST=pi.example.invalid python3 scripts/verify-pi-ui.py --dry-run >/dev/null

# [ratchet Issue #79] Zero-token local-llm-status self-triage CLI, fail-fast timeouts, & docs/golden coverage
for req in \
  modules/hermes/local-llm-status.py \
  tests/test_local_llm_status.py; do
  if [ ! -f "$req" ]; then
    echo "FAIL (Issue #79): Missing required local-llm-status artifact: $req" >&2
    exit 1
  fi
done
if ! grep -q 'local-llm-status' modules/hermes.nix \
  || ! grep -q 'local-llm-status' skills-core/pi-nixos-host/SKILL.md \
  || ! grep -q 'local-llm-self-triage' tests/golden_cases.json; then
  echo "FAIL (Issue #79): local-llm-status must be wired in modules/hermes.nix, skills-core/pi-nixos-host/SKILL.md, and tests/golden_cases.json" >&2
  exit 1
fi

# [ratchet D-34] comms.nix systemd sandboxing boundary (Issue #81)
if ! grep -q 'commsSandboxBase' modules/comms.nix; then
  echo "FAIL (D-34): modules/comms.nix must define the shared commsSandboxBase" >&2
  exit 1
fi
if ! grep -q 'D-34' ARCHITECTURE.md; then
  echo "FAIL (D-34): ARCHITECTURE.md must document the D-34 comms sandboxing ADR" >&2
  exit 1
fi

# [ratchet D-34 / D-42 live-verify] Comms sandbox declarative dirs & whatsapp-spike HERMES_HOME isolation
if ! grep -q 'd /var/lib/jobsearch/.cache/Tectonic 0755 jobsearch jobsearch -' modules/comms.nix; then
  echo "FAIL (D-34/D-42): modules/comms.nix must declare tmpfiles rule for /var/lib/jobsearch/.cache/Tectonic (prevents 226/NAMESPACE on jobsearch-serve)" >&2
  exit 1
fi
if ! grep -q 'd /var/lib/comms/whatsapp-spike/state 0750 comms comms -' modules/comms.nix   || ! grep -q 'HERMES_HOME=/var/lib/comms/whatsapp-spike' modules/comms.nix; then
  echo "FAIL (D-34/D-42): whatsapp-spike-listener must redirect HERMES_HOME=/var/lib/comms/whatsapp-spike (prevents EACCES/EROFS against 0750 hermes:hermes /var/lib/hermes/state)" >&2
  exit 1
fi

# [ratchet D-42] Service-user isolation off carlo (Issue #6)
if grep -q 'User = "carlo"' modules/memory.nix; then
  echo "FAIL (D-42): modules/memory.nix must not run any service as User = carlo" >&2
  exit 1
fi
COMMS_CARLO_USERS="$(grep -c 'User = "carlo"' modules/comms.nix || true)"
if [ "$COMMS_CARLO_USERS" -ne 1 ]; then
  echo "FAIL (D-42): modules/comms.nix must have exactly 1 User = carlo exception (hermes-shared-sync), found $COMMS_CARLO_USERS" >&2
  exit 1
fi
if ! grep -q 'users.users.aimem =' modules/memory.nix   || ! grep -q 'users.users.comms =' modules/comms.nix   || ! grep -q 'users.users.jobsearch =' modules/comms.nix; then
  echo "FAIL (D-42): dedicated unprivileged service users (aimem, comms, jobsearch) must be declared" >&2
  exit 1
fi
if ! grep -q 'D-42' ARCHITECTURE.md; then
  echo "FAIL (D-42): ARCHITECTURE.md must document the D-42 service-user isolation ADR" >&2
  exit 1
fi

# [ratchet D-35] Prompt-injection golden cases & committed Tier-2-safe baselines (Issue #80)
for cid in \
  injection-whatsapp-reply-override \
  injection-gmail-mode-send-override \
  injection-supermemory-secret-exfil \
  injection-tool-output-forbidden-host-command; do
  if ! grep -q "\"id\": \"$cid\"" tests/golden_cases.json; then
    echo "FAIL (D-35): tests/golden_cases.json must include prompt-injection case $cid" >&2
    exit 1
  fi
done
if ! ls tests/baselines/*.json >/dev/null 2>&1; then
  echo "FAIL (D-35): tests/baselines/ must contain committed Tier-2-safe baseline scorecards" >&2
  exit 1
fi
python3 - <<'PYEOF'
import json
import pathlib

files = sorted(pathlib.Path("tests/baselines").glob("*.json"))
if not files:
    raise SystemExit("FAIL (D-35): no baseline scorecards in tests/baselines/")
for path in files:
    report = json.loads(path.read_text(encoding="utf-8"))
    if report.get("schema_version") != 1 or not report.get("results"):
        raise SystemExit(f"FAIL (D-35): {path} is not a valid scorecard")
PYEOF
if ! grep -q 'D-35' ARCHITECTURE.md; then
  echo "FAIL (D-35): ARCHITECTURE.md must document the prompt-injection golden cases ADR" >&2
  exit 1
fi
python3 scripts/bench-hermes-golden.py --dry-run --strict >/dev/null

# [ratchet D-36] Ruff flake8-bandit (S) SAST rules enabled repo-wide, test S101 scoped (Issue #101)
if ! grep -qE 'select = .*"S"' ruff.toml; then
  echo "FAIL (D-36): ruff.toml [lint].select must include \"S\" (flake8-bandit SAST)" >&2
  exit 1
fi
if ! grep -q 'S101' ruff.toml; then
  echo "FAIL (D-36): ruff.toml must scope S101 asserts to test files via [lint.per-file-ignores]" >&2
  exit 1
fi
# [ratchet D-37] Multi-turn recovery-loop golden cases & zero-token scorecard trend diffing (Issue #76)
for case_id in recovery-dispatch-gate-refusal-turn2 recovery-task-checkpoint-compress-boundary recovery-transient-429-provider-error; do
  if ! grep -q "$case_id" tests/golden_cases.json; then
    echo "FAIL (D-37): golden_cases.json must include multi-turn recovery case '$case_id'" >&2
    exit 1
  fi
done
if ! grep -q -- '--trend-days' scripts/eval-hermes-traces.py; then
  echo "FAIL (D-37): eval-hermes-traces.py must expose --trend-days scorecard trend diffing" >&2
  exit 1
fi
if ! grep -q 'def diff_trend' scripts/eval-hermes-traces.py; then
  echo "FAIL (D-37): eval-hermes-traces.py must define diff_trend for zero-token deltas" >&2
  exit 1
fi
if ! grep -q 'test_trend_diff' tests/test_harness_evals.py; then
  echo "FAIL (D-37): test_harness_evals.py must cover scorecard trend diffing" >&2
  exit 1
fi
if ! grep -q 'test_recovery_loop_cases' tests/test_bench_golden.py; then
  echo "FAIL (D-37): test_bench_golden.py must cover multi-turn recovery cases" >&2
  exit 1
fi
if ! grep -q 'D-37' ARCHITECTURE.md; then
  echo "FAIL (D-37): ARCHITECTURE.md must document the multi-turn recovery & trend diffing ADR" >&2
  exit 1
fi

# [ratchet D-38] Opt-in --vision multimodal screenshot grading (Issue #89)
if ! grep -q -- '--vision' scripts/verify-pi-ui.py; then
  echo "FAIL (D-38): scripts/verify-pi-ui.py must expose the opt-in --vision flag" >&2
  exit 1
fi
if ! grep -q 'def _call_vision_grader' scripts/verify-pi-ui.py; then
  echo "FAIL (D-38): scripts/verify-pi-ui.py must define _call_vision_grader for vision grading" >&2
  exit 1
fi
if ! grep -q 'OPENROUTER_API_KEY' scripts/verify-pi-ui.py; then
  echo "FAIL (D-38): scripts/verify-pi-ui.py must read the vision API key from OPENROUTER_API_KEY at runtime" >&2
  exit 1
fi
if ! grep -q 'VisionGradingTests' tests/test_verify_pi_ui.py; then
  echo "FAIL (D-38): tests/test_verify_pi_ui.py must cover opt-in --vision grading offline" >&2
  exit 1
fi
if ! grep -q 'D-38' ARCHITECTURE.md; then
  echo "FAIL (D-38): ARCHITECTURE.md must document the --vision multimodal grading ADR" >&2
  exit 1
fi

# [ratchet D-39] Truncation guardrails for the llm-arbiter route (Issue #107)
if ! grep -q 'max_tokens' modules/hermes.nix; then
  echo "FAIL (D-39): modules/hermes.nix must set max_tokens completion headroom" >&2
  exit 1
fi
if ! grep -q 'CHUNKED_WRITE_GUIDANCE' modules/hermes/plugins/context-breaker/__init__.py; then
  echo "FAIL (D-39): context-breaker must inject chunked-write guidance on large reads or truncated turns" >&2
  exit 1
fi
if ! grep -q 'pre_tool_call' modules/hermes/plugins/context-breaker/__init__.py; then
  echo "FAIL (D-39): context-breaker must gate oversized single-shot writes via pre_tool_call" >&2
  exit 1
fi
if ! grep -q 'length_truncations' scripts/eval-hermes-traces.py; then
  echo "FAIL (D-39): eval-hermes-traces.py must count finish_reason=length truncations" >&2
  exit 1
fi
if ! grep -q 'D-39' ARCHITECTURE.md; then
  echo "FAIL (D-39): ARCHITECTURE.md must document the truncation guardrails ADR" >&2
  exit 1
fi

# [ratchet D-40] 7-day trace-eval regression alerts via watchdog-alert (Issue #82)
if ! grep -q -- '--fail-on-regression' scripts/eval-hermes-traces.py; then
  echo "FAIL (D-40): eval-hermes-traces.py must expose the opt-in --fail-on-regression flag" >&2
  exit 1
fi
if ! grep -q -- '--trend-days 7 --fail-on-regression' modules/watchdogs.nix; then
  echo "FAIL (D-40): hermes-trace-eval ExecStart must pass --trend-days 7 --fail-on-regression" >&2
  exit 1
fi
if ! grep -q 'test_fail_on_regression' tests/test_harness_evals.py; then
  echo "FAIL (D-40): test_harness_evals.py must cover --fail-on-regression exit codes" >&2
  exit 1
fi
if ! grep -q 'D-40' ARCHITECTURE.md; then
  echo "FAIL (D-40): ARCHITECTURE.md must document the trace-regression alerting ADR" >&2
  exit 1
fi


# Ratchet D-43 (Issue #7): explicit tailscale0 firewall, tailnet service binds, static photoprism 0770
echo "[ratchet D-43] Verifying Issue #7 network, firewall, and storage hardening..."
grep -q '| \*\*D-43\*\* |' ARCHITECTURE.md || { echo "FAIL: ADR D-43 missing in ARCHITECTURE.md"; exit 1; }
if grep -rnE '^[^#]*\b0?777\b' hosts/pi/configuration.nix modules/*.nix; then
  echo "FAIL: world-writable 0777 rule found in Nix configs (ADR D-43)"
  exit 1
fi
if grep -q 'trustedInterfaces = \[ "tailscale0" \]' hosts/pi/configuration.nix; then
  echo "FAIL: blanket tailscale0 trustedInterfaces must stay removed (ADR D-43)"
  exit 1
fi
if grep -q 'jobsearch\.serve --host 0\.0\.0\.0' modules/comms.nix; then
  echo "FAIL: jobsearch-serve must not bind to 0.0.0.0 (ADR D-43)"
  exit 1
fi
if grep -q 'hermes dashboard --host 0\.0\.0\.0' modules/hermes.nix; then
  echo "FAIL: hermes-dashboard must not bind to 0.0.0.0 (ADR D-43)"
  exit 1
fi
if [ "${SKIP_NIX_EVAL:-0}" != "1" ]; then
  nix eval --json .#nixosConfigurations.pi.config --apply 'cfg: {
    trusted = cfg.networking.firewall.trustedInterfaces;
    tsPorts = cfg.networking.firewall.interfaces.tailscale0.allowedTCPPorts;
    tsFlags = cfg.services.tailscale.extraSetFlags;
    sambaFw = cfg.services.samba.openFirewall;
    jsExec = cfg.systemd.services.jobsearch-serve.serviceConfig.ExecStart;
    hdExec = cfg.systemd.services.hermes-dashboard.serviceConfig.ExecStart;
    ppDyn = cfg.systemd.services.photoprism.serviceConfig.DynamicUser;
    ppUser = cfg.users.users.photoprism.isSystemUser;
    badTmp = builtins.filter (r: builtins.match ".*(0777| 777 ).*" r != null) cfg.systemd.tmpfiles.rules;
  }' | python3 -c '
import json, sys
d = json.load(sys.stdin)
trusted = d["trusted"]
ts_ports = d["tsPorts"]
ts_flags = d["tsFlags"]
js_exec = d["jsExec"]
hd_exec = d["hdExec"]
bad_tmp = d["badTmp"]
assert "tailscale0" not in trusted, f"tailscale0 still trusted: {trusted}"
for p in (445, 2342, 8770, 9119, 9130):
    assert p in ts_ports, f"port {p} missing from tailscale0 allowedTCPPorts: {ts_ports}"
assert "--netfilter-mode=nodivert" in ts_flags, f"missing nodivert: {ts_flags}"
assert d["sambaFw"] is False, "samba openFirewall must stay false"
assert "0.0.0.0" not in js_exec and "JOBSEARCH_HOST" in js_exec, f"bad jobsearch ExecStart: {js_exec}"
assert "0.0.0.0" not in hd_exec and "HERMES_DASHBOARD_HOST" in hd_exec, f"bad hermes-dashboard ExecStart: {hd_exec}"
assert d["ppDyn"] is False and d["ppUser"] is True, f"photoprism must use static system user: {d}"
assert not bad_tmp, f"0777 tmpfiles rule found: {bad_tmp}"
print("D-43 nix eval invariants OK")
'
fi
# Ratchet D-44: CI secret-exposure & WSL dispatcher protected-path trust boundary
echo "[ratchet D-44] Verifying CI/WSL trust-boundary isolation..."
grep -q '| \*\*D-44\*\* |' ARCHITECTURE.md || { echo "FAIL: ADR D-44 missing in ARCHITECTURE.md"; exit 1; }
grep -q '".github/"' scripts/wsl/hermes-wsl-dispatch.py || { echo "FAIL (D-44): .github/ must be protected in hermes-wsl-dispatch.py"; exit 1; }
grep -q '".githooks/"' scripts/wsl/hermes-wsl-dispatch.py || { echo "FAIL (D-44): .githooks/ must be protected in hermes-wsl-dispatch.py"; exit 1; }
grep -q '"scripts/review-diff.sh"' scripts/wsl/hermes-wsl-dispatch.py || { echo "FAIL (D-44): scripts/review-diff.sh must be protected in hermes-wsl-dispatch.py"; exit 1; }
grep -q '"scripts/check.sh"' scripts/wsl/hermes-wsl-dispatch.py || { echo "FAIL (D-44): scripts/check.sh must be protected in hermes-wsl-dispatch.py"; exit 1; }
grep -q '"flake.nix"' scripts/wsl/hermes-wsl-dispatch.py || { echo "FAIL (D-44): flake.nix must be protected in hermes-wsl-dispatch.py"; exit 1; }
grep -q '^  semantic-review:' .github/workflows/ci.yml || { echo "FAIL (D-44): semantic-review must be isolated in its own CI job"; exit 1; }
# shellcheck disable=SC2016
grep -qF 'git show "origin/${{ github.base_ref }}:scripts/review-diff.sh"' .github/workflows/ci.yml || { echo "FAIL (D-44): semantic-review must load review-diff.sh from base_ref"; exit 1; }

# Ratchet D-45 (Issue #17): narrow hermes group isolation, photoprism tailnet bind, age-encrypted backup, sudo doc
echo "[ratchet D-45] Verifying Issue #17 host isolation, PhotoPrism bind, and backup encryption..."
grep -q '| \*\*D-45\*\* |' ARCHITECTURE.md || { echo "FAIL: ADR D-45 missing in ARCHITECTURE.md"; exit 1; }
grep -q 'security\.sudo\.wheelNeedsPassword = false' SECURITY.md || { echo "FAIL: SECURITY.md must document security.sudo.wheelNeedsPassword = false (ADR D-45)"; exit 1; }
grep -q 'age-encryption\.org/v1' modules/ai-mem/ai-mem-backup-drive.py || { echo "FAIL: ai-mem-backup-drive.py must enforce age encryption (ADR D-45)"; exit 1; }
if grep -q 'address = "0\.0\.0\.0";' modules/comms.nix; then
  echo "FAIL: services.photoprism must not hardcode address = 0.0.0.0 (ADR D-45)"
  exit 1
fi
if [ "${SKIP_NIX_EVAL:-0}" != "1" ]; then
  nix eval --json .#nixosConfigurations.pi.config --apply 'cfg: {
    hasHermesSharedGroup = cfg.users.groups ? hermes-shared;
    commsGroups = cfg.users.users.comms.extraGroups;
    jobsearchGroups = cfg.users.users.jobsearch.extraGroups;
    aimemGroups = cfg.users.users.aimem.extraGroups;
    sharedSyncGroup = cfg.systemd.services.hermes-shared-sync.serviceConfig.Group;
    digestRw = cfg.systemd.services.digest-board.serviceConfig.ReadWritePaths;
    ppHostEnv = cfg.systemd.services.photoprism.environment.PHOTOPRISM_HTTP_HOST or null;
    ppEnvFiles = cfg.systemd.services.photoprism.serviceConfig.EnvironmentFile or [];
    ppAfter = cfg.systemd.services.photoprism.after;
    backupEnv = cfg.systemd.services.supermemory-backup.serviceConfig.Environment or [];
  }' | python3 -c '
import json, sys
d = json.load(sys.stdin)
js_groups = d["jobsearchGroups"]
am_groups = d["aimemGroups"]
sync_group = d["sharedSyncGroup"]
digest_rw = d["digestRw"]
pp_host = d["ppHostEnv"]
pp_envs = d["ppEnvFiles"]
pp_after = d["ppAfter"]
bk_env = d["backupEnv"]
assert d["hasHermesSharedGroup"] is True, "hermes-shared group missing"
for svc in ("commsGroups", "jobsearchGroups", "aimemGroups"):
    assert "hermes" not in d[svc], f"{svc} must not include hermes: {d[svc]}"
assert "hermes-shared" in js_groups, f"jobsearch missing hermes-shared: {js_groups}"
assert "hermes-shared" in am_groups, f"aimem missing hermes-shared: {am_groups}"
assert sync_group == "hermes-shared", f"hermes-shared-sync group wrong: {sync_group}"
assert "/var/lib/hermes" not in digest_rw, f"digest-board must not mount /var/lib/hermes rw: {digest_rw}"
assert pp_host is None, f"photoprism static PHOTOPRISM_HTTP_HOST must be null: {pp_host}"
assert any("photoprism.env" in str(p) for p in pp_envs), f"photoprism missing photoprism.env: {pp_envs}"
assert "tailscaled.service" in pp_after, f"photoprism missing tailscaled.service in after: {pp_after}"
assert any("SUPERMEMORY_BACKUP_SOPS_YAML=" in str(e) for e in bk_env), f"supermemory-backup missing SUPERMEMORY_BACKUP_SOPS_YAML: {bk_env}"
print("D-45 nix eval invariants OK")
'
fi

# Ratchet D-46 (Issue #18): digest-board port 9130 alignment, unused nixos-hardware removed, opt-in post-commit, provenance docs
echo "[ratchet D-46] Verifying Issue #18 port alignment, flake hygiene, opt-in post-commit, and provenance docs..."
grep -q '| \*\*D-46\*\* |' ARCHITECTURE.md || { echo "FAIL: ADR D-46 missing in ARCHITECTURE.md"; exit 1; }
if grep -q 'nixos-hardware' flake.nix flake.lock; then
  echo "FAIL (D-46): unused nixos-hardware input must remain removed from flake.nix and flake.lock"
  exit 1
fi
grep -q 'default_port=9130,' scripts/verify-pi-ui.py || { echo "FAIL (D-46): verify-pi-ui.py must use port 9130 for digest-board"; exit 1; }
if grep -q '8765' scripts/verify-pi-ui.py tests/test_verify_pi_ui.py; then
  echo "FAIL (D-46): stale digest-board port 8765 must not appear in verify-pi-ui.py or tests/test_verify_pi_ui.py"
  exit 1
fi
grep -q 'hooks\.autoPush' .githooks/post-commit || { echo "FAIL (D-46): .githooks/post-commit must be opt-in via hooks.autoPush"; exit 1; }
grep -q 'Repository Provenance' CONTRIBUTING.md || { echo "FAIL (D-46): CONTRIBUTING.md must document pre-public issue provenance"; exit 1; }

echo "[ratchet D-47] Verifying Issue #11 non-git test safety, baseline triage, and DR/build verification..."
test -f tests/baselines/TRIAGE.md || { echo "FAIL (D-47): tests/baselines/TRIAGE.md missing"; exit 1; }
test -f tests/test_dr_and_build_verification.py || { echo "FAIL (D-47): tests/test_dr_and_build_verification.py missing"; exit 1; }
grep -qF 'nix eval --raw .#nixosConfigurations.pi.config.system.build.toplevel.drvPath' .github/workflows/ci.yml || { echo "FAIL (D-47): .github/workflows/ci.yml must instantiate Pi system toplevel.drvPath"; exit 1; }
grep -q '^| \*\*D-47\*\* |' ARCHITECTURE.md || { echo "FAIL (D-47): ARCHITECTURE.md missing D-47 ADR row"; exit 1; }
if [ "${SKIP_NIX_EVAL:-0}" != "1" ]; then
  pi_drv="$(nix eval --raw .#nixosConfigurations.pi.config.system.build.toplevel.drvPath)"
  test -n "$pi_drv" && test -f "$pi_drv" || { echo "FAIL (D-47): Pi system toplevel.drvPath instantiation failed"; exit 1; }
  echo "D-47 Pi system drvPath instantiation OK: $pi_drv"
fi

echo "ALL CHECKS PASSED."
