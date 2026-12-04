---
name: pi-nixos-host
description: How to inspect services, ports, storage, packages, and custody boundaries on the declarative NixOS Raspberry Pi 4B without drifting or scanning /nix/store.
---

# Pi NixOS Host Navigation

1. **Read `/etc/host-manifest.md` first** before probing services, ports, mounts, or packages. It is generated directly by NixOS from the active flake configuration.
2. **Service & log checks:** Use `systemctl status <unit> --no-pager` and `journalctl -u <unit> -n 50 --no-pager`. Never recursively `grep` or `find` inside `/nix/store/`.
3. **Package policy (declarative host):**
   - Never run `nix-env` or `nix profile install`.
   - For a one-off CLI tool, run it ephemerally via `nix run nixpkgs#<pkg> -- <args>` or `nix shell nixpkgs#<pkg> -c <cmd>` (`nixpkgs` is pinned to the host flake registry).
   - Permanent packages, services, and OS config changes must be declared in `pi-nixos` on WSL2/PC and deployed remotely via `nixos-rebuild`.
4. **Secrets & hardware boundaries:**
   - Service secrets are decrypted at boot by `sops-nix` into `/run/secrets/` with `0400` permissions. Never dump or extract plaintext credentials, and never search `/nix/store/` for passwords.
   - `pi-nixos` and `gh` authentication intentionally live on WSL2, not on the Pi.
   - Never mount, read, or modify the legacy Debian 13 SD card (physical rollback).
