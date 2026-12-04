#!/usr/bin/env bash
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

echo "[1/8] Checking for untracked .nix files (flakes ignore untracked files)..."
UNTRACKED_NIX="$(git ls-files --others --exclude-standard -- '*.nix')"
if [ -n "$UNTRACKED_NIX" ]; then
  echo "FAIL: Untracked .nix files found. Run 'git add' before evaluating:"
  echo "$UNTRACKED_NIX"
  exit 1
fi

echo "[2/8] Checking secrets/pi.yaml is SOPS-encrypted and no plaintext keys are tracked (D-03)..."
if ! grep -q "^sops:" secrets/pi.yaml; then
  echo "FAIL (D-03): secrets/pi.yaml is missing SOPS metadata and may be plaintext!"
  exit 1
fi
if git grep -qE 'tskey-auth-|AGE-SECRET-KEY-|BEGIN OPENSSH PRIVATE KEY' -- ':!scripts/check.sh'; then
  echo "FAIL (D-03): Potential plaintext secret detected in tracked files:"
  git grep -nE 'tskey-auth-|AGE-SECRET-KEY-|BEGIN OPENSSH PRIVATE KEY' -- ':!scripts/check.sh'
  exit 1
fi

echo "[3/8] Checking nix.settings.trusted-users is preserved (D-01)..."
if ! grep -q 'trusted-users.*@wheel' hosts/pi/configuration.nix; then
  echo "FAIL (D-01): hosts/pi/configuration.nix must keep trusted-users = [ \"root\" \"@wheel\" ];"
  exit 1
fi

echo "[4/8] Checking nixos-hardware raspberry-pi-4 module is not imported (D-02)..."
if grep -q 'nixos-hardware\.nixosModules\.raspberry-pi-4' flake.nix hosts/pi/configuration.nix; then
  echo "FAIL (D-02): Do not import nixos-hardware.nixosModules.raspberry-pi-4 (triggers QEMU kernel compile)."
  exit 1
fi

echo "[5/8] Checking no destructive autoFormat/mkfs targets /mnt/ssd (D-09)..."
if git grep -qE 'autoFormat\s*=\s*true' -- '*.nix'; then
  echo "FAIL (D-09): autoFormat = true is forbidden in Nix configs (protects /mnt/ssd)."
  exit 1
fi

echo "[6/8] Checking Samba stays tailnet-only without bind interfaces only (D-10)..."
if grep -qE 'openFirewall\s*=\s*true|"bind interfaces only"\s*=\s*"yes"' hosts/pi/configuration.nix; then
  echo "FAIL (D-10): Samba must keep openFirewall = false and omit bind interfaces only = yes."
  exit 1
fi

echo "[7/8] Checking Supermemory module invariants (D-08, D-11, D-12)..."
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

echo "[8/8] Evaluating aarch64-linux Pi configuration on WSL2..."
nix eval .#nixosConfigurations.pi.config.system.build.toplevel.drvPath >/dev/null

echo "ALL CHECKS PASSED."
