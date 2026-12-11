# Security Policy

## Secret Management & Data Classification

This repository contains a declarative NixOS configuration for a personal Raspberry Pi 4B host. It enforces a strict two-tier data classification boundary:

- **Tier 1 (Encrypted only via `sops-nix` + `age` in `secrets/pi.yaml`):** API keys, tokens, webhooks, private keys, specific Tailscale (`100.x.y.z`) or LAN host IPs, MAC addresses, device serials, and personal/family identifiers. Plaintext Tier-1 values are never committed to Git and are guarded mechanically by `scripts/check.sh` (`net-id-guard`) and `gitleaks` in CI.
- **Tier 2 (Public-safe in Git):** NixOS modules, systemd unit definitions, ports, resource limits, RFC/loopback ranges (`127.0.0.1`, `100.64.0.0/10`, `::1`), and `sops.placeholder.*` references.

`secrets/pi.yaml` is encrypted to the repository owner's `age` public keys declared in `.sops.yaml` and cannot be decrypted without the corresponding private keys.

## Enforcement Boundaries: Hard Controls vs. Soft Operational Guardrails

To keep the threat model honest, controls in `tfwe/pi-nixos` are explicitly separated into **hard security boundaries** and **soft, availability-biased operational guardrails**:

### Hard Security Boundaries (OS, Kernel, Crypto & Network Enforced)
- **Secret custody (`D-03`):** `sops-nix` + `age` runtime decryption to `/run/secrets/` (`0400`/`0440` or systemd `LoadCredential`), verified by `net-id-guard`, `review-diff.sh`, and full-history `gitleaks`.
- **Kernel sandboxing & service-user isolation (`D-24`, `D-34`, `D-42`, `D-43`, `D-45`, `D-56`):** `hermes`, `aimem`, `comms`, `jobsearch`, `photoprism`, and `govee` run as dedicated unprivileged system accounts with `ProtectSystem = "strict"`, `ProtectHome = true`, `PrivateTmp = true`, and `NoNewPrivileges = true` (with `hermes-shared-sync` as the sole documented non-networked `carlo` `ProtectHome = "read-only"` bridge), plus `0770 photoprism:photoprism` storage. `comms`, `jobsearch`, and `aimem` are removed from group `hermes`; cross-service sharing uses the dedicated `hermes-shared` group and scoped POSIX ACLs, and `digest-board` write access under `/var/lib/hermes` is restricted to `scripts/` and `state/`.
- **Client-side encrypted off-host backups (`D-45`):** `supermemory-backup.service` encrypts Supermemory PGlite snapshots client-side with `age` (`.tar.gz.age`) to the public `age1` recipients in `.sops.yaml` before uploading to Google Drive, requiring zero private keys on the Pi during backup.
- **Cross-host SSH custody boundary (`D-41`, `D-44`):** `wsl-run` targets an unprivileged `hermes-runner` WSL2 user restricted by SSH `authorized_keys` (`command=...,restrict`), `sshd_config.d/90-hermes-runner.conf`, and a root-owned Python `ForceCommand` allowlist (`scripts/wsl/hermes-wsl-dispatch.py`, `shell=False`) with zero access to `carlo`'s SOPS keys, `gh` auth, or `sudo`.
- **Tailnet firewall & service binds (`D-43`, `D-45`, `D-56`):** Explicit `networking.firewall.interfaces.tailscale0.allowedTCPPorts = [ 445 2342 8770 8900 9119 9130 ]` paired with `services.tailscale.extraSetFlags = [ "--netfilter-mode=nodivert" ]`, tailnet-IP SOPS binds for `jobsearch-serve`, `govee-lights`, `hermes-dashboard`, `digest-board`, and `photoprism`, and `services.samba.openFirewall = false`.
- **Operator admin model (`hosts/pi/configuration.nix`):** `security.sudo.wheelNeedsPassword = false` is intentionally enabled for the sole `wheel` admin account (`carlo`) so remote `nixos-rebuild --target-host pi --sudo` deployments from the WSL2 control plane succeed non-interactively. This is bounded by SSH key-only authentication (`PasswordAuthentication = false`, `KbdInteractiveAuthentication = false`, `PermitRootLogin = "no"`) and strict isolation of all background daemons off `carlo` (`D-42`, `D-45`).
- **Structural outbound-comms locks (`D-06`):** `WHATSAPP_READ_ONLY=1` / `ARM_READ_ONLY_GUARD=1` and `GMAIL_MODE=draft-only` enforced in service environments.

### Soft, Availability-Biased Operational Guardrails (Not Hard Security Boundaries)
- **Fail-open runtime hooks (`D-23`, `D-39`):** `api-spend-breaker` mode-file enforcement in `context-breaker` (`pre_llm_call`) and `dispatch-envelope-gate` (`pre_tool_call`), as well as truncation and write-size gates, intentionally **fail open** on hook errors or dry-run markers so a broken guardrail cannot wedge the agent.
- **Tool `approvals.deny` globs & prompt rules (`SOUL.md`, `AGENTS.md`):** Pattern-based command denylists and system-prompt rules reduce operator mistakes and token waste, but are bypassable by a sufficiently adversarial or prompt-injected model and are never relied upon for containment.
- **Authoritative spending cap:** **Provider-side billing caps** (e.g., OpenRouter API key and account credit limits) are the true hard spending limit. The Pi-side `$7/$10` `api-spend-breaker` is an operational early-warning and soft circuit breaker layered on top.

## Reporting a Vulnerability or Accidental Leak

If you discover a security vulnerability, misconfiguration, or accidental Tier-1 leak in this repository:

1. **Do not** open a public GitHub issue or pull request containing sensitive details.
2. Report it privately using GitHub **Private Vulnerability Reporting** (Security tab -> *Report a vulnerability*) on `tfwe/pi-nixos`.
3. Include the affected file path or commit SHA and a brief description of the issue.

Reports will be reviewed on a best-effort basis by the solo maintainer.
