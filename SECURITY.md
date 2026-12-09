# Security Policy

## Secret Management & Data Classification

This repository contains a declarative NixOS configuration for a personal Raspberry Pi 4B host. It enforces a strict two-tier data classification boundary:

- **Tier 1 (Encrypted only via `sops-nix` + `age` in `secrets/pi.yaml`):** API keys, tokens, webhooks, private keys, specific Tailscale (`100.x.y.z`) or LAN host IPs, MAC addresses, device serials, and personal/family identifiers. Plaintext Tier-1 values are never committed to Git and are guarded mechanically by `scripts/check.sh` (`net-id-guard`) and `gitleaks` in CI.
- **Tier 2 (Public-safe in Git):** NixOS modules, systemd unit definitions, ports, resource limits, RFC/loopback ranges (`127.0.0.1`, `100.64.0.0/10`, `::1`), and `sops.placeholder.*` references.

`secrets/pi.yaml` is encrypted to the repository owner's `age` public keys declared in `.sops.yaml` and cannot be decrypted without the corresponding private keys.

## Reporting a Vulnerability or Accidental Leak

If you discover a security vulnerability, misconfiguration, or accidental Tier-1 leak in this repository:

1. **Do not** open a public GitHub issue or pull request containing sensitive details.
2. Report it privately using GitHub **Private Vulnerability Reporting** (Security tab -> *Report a vulnerability*) on `tfwe/pi-nixos`.
3. Include the affected file path or commit SHA and a brief description of the issue.

Reports will be reviewed on a best-effort basis by the solo maintainer.
