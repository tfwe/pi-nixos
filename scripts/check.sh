#!/usr/bin/env bash
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

echo "[1/7] Checking for untracked .nix files (flakes ignore untracked files)..."
UNTRACKED_NIX="$(git ls-files --others --exclude-standard -- '*.nix')"
if [ -n "$UNTRACKED_NIX" ]; then
  echo "FAIL: Untracked .nix files found. Run 'git add' before evaluating:"
  echo "$UNTRACKED_NIX"
  exit 1
fi

echo "[2/7] Checking secrets/pi.yaml is SOPS-encrypted and no plaintext keys are tracked (D-03)..."
if ! grep -q "^sops:" secrets/pi.yaml; then
  echo "FAIL (D-03): secrets/pi.yaml is missing SOPS metadata and may be plaintext!"
  exit 1
fi
if git grep -qE 'tskey-auth-|AGE-SECRET-KEY-|BEGIN OPENSSH PRIVATE KEY' -- ':!scripts/check.sh'; then
  echo "FAIL (D-03): Potential plaintext secret detected in tracked files:"
  git grep -nE 'tskey-auth-|AGE-SECRET-KEY-|BEGIN OPENSSH PRIVATE KEY' -- ':!scripts/check.sh'
  exit 1
fi

echo "[3/7] Checking nix.settings.trusted-users is preserved (D-01)..."
if ! grep -q 'trusted-users.*@wheel' hosts/pi/configuration.nix; then
  echo "FAIL (D-01): hosts/pi/configuration.nix must keep trusted-users = [ \"root\" \"@wheel\" ];"
  exit 1
fi

echo "[4/7] Checking nixos-hardware raspberry-pi-4 module is not imported (D-02)..."
if grep -q 'nixos-hardware\.nixosModules\.raspberry-pi-4' flake.nix hosts/pi/configuration.nix; then
  echo "FAIL (D-02): Do not import nixos-hardware.nixosModules.raspberry-pi-4 (triggers QEMU kernel compile)."
  exit 1
fi

echo "[5/7] Checking no destructive autoFormat/mkfs targets /mnt/ssd (D-09)..."
if git grep -qE 'autoFormat\s*=\s*true' -- '*.nix'; then
  echo "FAIL (D-09): autoFormat = true is forbidden in Nix configs (protects /mnt/ssd)."
  exit 1
fi

echo "[6/7] Checking Samba stays tailnet-only without bind interfaces only (D-10)..."
if grep -qE 'openFirewall\s*=\s*true|"bind interfaces only"\s*=\s*"yes"' hosts/pi/configuration.nix; then
  echo "FAIL (D-10): Samba must keep openFirewall = false and omit bind interfaces only = yes."
  exit 1
fi

echo "[7/7] Evaluating aarch64-linux Pi configuration on WSL2..."
nix eval .#nixosConfigurations.pi.config.system.build.toplevel.drvPath >/dev/null

echo "ALL CHECKS PASSED."
