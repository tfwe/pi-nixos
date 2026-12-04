# pi-nixos

Declarative NixOS flake for a Raspberry Pi 4B front-door personal assistant (Hermes + Supermemory), built on Ubuntu WSL2 and deployed remotely.

## Purpose & Scope

Replaces hand-maintained Debian state with an immutable, reproducible OS and service configuration serving two goals:

1. **Career & portfolio engineering:** Detached repo-local `agy` coding lanes (`lane-run.sh`), verified portfolio repos, and `/home/carlo/resume/facts.yaml` as single career source of truth.
2. **Personal notification filter & correspondence:** Daily action digest, structurally read-only WhatsApp summaries (`armReadOnlyGuard`), and draft-only Gmail threads (human reviews and sends).

Project-specific coding rules, skills, and `check.sh` gates live inside each project's `.agents/` directory—never in the global Pi Hermes home.

## Verified Stage 0 State (2026-12-04)

| Component | Verified State |
| :--- | :--- |
| Hardware | Raspberry Pi 4 Model B Rev 1.5, 3.7 GiB RAM, `aarch64` |
| OS | NixOS 26.11 (cached mainline `nixpkgs` kernel; no `nixos-hardware` kernel compile) |
| OS Storage | 58G SD card (`/dev/mmcblk0p2` expanded online, ~52G free) |
| Data Storage | 256 GB Toshiba NVMe SSD in RTL9210 USB enclosure (`/mnt/ssd`, 166 GB PhotoPrism + Supermemory) — **unplugged until Stage 1** |
| Memory / Swap | `zramSwap` active (`1.8G`, `zstd`, 50% RAM) |
| Network | Tailscale active at `<TAILSCALE_IP_1>` (hostname `pi`) |
| Secrets | `sops-nix` + `age` using `/etc/ssh/ssh_host_ed25519_key` |
| Control Plane | Ubuntu WSL2 with Determinate Nix + `qemu-user-binfmt` (`gh` auth stays on WSL2) |

## 4-Stage Rollout Plan

- **Stage 0 — Base OS & Deploy Pipeline (Complete):** NixOS 26.11 on spare 58G SD card, SSH, Tailscale, `zramSwap`, `sops-nix`, remote WSL2 deploy. Legacy Debian 13 (trixie) SD card remains untouched as physical rollback; NVMe SSD unplugged.
- **Stage 1 — SSD, SMB & Memory Hub (Next):** Plug in `/mnt/ssd` with a `nofail` mount unit + RTL9210 USB-reset service, tailnet-only SMB, local Supermemory (`:6767`), and `ai-mem-ingest` / `ai-mem-publish` / `supermemory-backup` timers.
- **Stage 2 — Hermes Managed Mode & Guardrails:** Declare `hermes-gateway`, `hermes-dashboard`, `antigravity-cli-daemon`, lean `SOUL.md` (`<= 100` lines), read-only `skills-core/`, Git-backed `/var/lib/hermes/skills-mutable/`, 3 active plugins (`dispatch-envelope-gate`, `context-breaker`, `advanced-delegation`), and the `$7/mo` warn / `$10/mo` hard spend breaker.
- **Stage 3 — Comms, Watchdogs & Cutover:** Declare `whatsapp-spike-listener` (read-only), `digest-board`, `jobsearch-serve`, `photoprism`, and Persistence Law watchdogs. Run 48h green, migrate `/var/lib/supermemory/` and `skills-mutable/`, lock `flake.lock`, and retire the Debian 13 SD card.

## Repository Layout

```text
~/pi-nixos/
├── flake.nix                  # [Stage 0] Pins nixpkgs (nixos-26.11) & sops-nix; later hermes-agent
├── flake.lock                 # [Stage 0] Locked flake inputs
├── .sops.yaml                 # [Stage 0] age public keys (WSL2 operator + Pi ed25519 host key)
├── secrets/pi.yaml            # [Stage 0] SOPS-encrypted secrets
├── hosts/pi/configuration.nix # [Stage 0] Pi 4B base, extlinux, zramSwap, Tailscale, sops-nix
├── modules/                   # [Planned: Stages 1–3] hermes.nix, memory.nix, comms.nix, watchdogs.nix
├── skills-core/               # [Planned: Stage 2] Immutable core skills
├── README.md                  # Human overview & operations
└── AGENTS.md                  # Strict machine-facing rules for coding agents
```

## WSL2 Operations

Run all commands from `~/pi-nixos` in Ubuntu WSL2 (never run Nix builds on the Pi):

```bash
# Deploy to Pi over Tailscale
nix develop --command nixos-rebuild switch \
  --flake .#pi \
  --target-host carlo@<TAILSCALE_IP_1> \
  --sudo

# Stage without changing default boot entry (reverts on reboot)
nix develop --command nixos-rebuild test \
  --flake .#pi \
  --target-host carlo@<TAILSCALE_IP_1> \
  --sudo

# Edit encrypted secrets
nix develop --command sops secrets/pi.yaml

# Re-encrypt after changing keys in .sops.yaml
nix develop --command sops updatekeys secrets/pi.yaml
```

## Rollback & Key-Backup Rules

- **Generation rollback:** `ssh carlo@<TAILSCALE_IP_1> sudo nixos-rebuild switch --rollback` (or pick the previous generation at boot).
- **Physical rollback:** Keep the Debian 13 SD card untouched until Stage 3 runs 48h green.
- **Offline key backups (outside Git):**
  1. WSL2 operator `age` key: `~/.config/sops/age/keys.txt`
  2. Pi SSH host key: `/etc/ssh/ssh_host_ed25519_key`
- **Never commit** plaintext secrets, `.env` files, or private keys.

## Workflow

GitHub Issues (`gh issue list`) is the single tracker for what is done vs. remaining. Never edit `/etc/*` or systemd units live on the Pi without committing to this repo.

Start every new AI session with:
> Read `AGENTS.md` and `ARCHITECTURE.md`. We are working **only** on Issue `#N` (`<1-line goal>`). Acceptance check: `<exact ssh command>`. Do not touch unrelated modules; run `./scripts/check.sh` before finishing.
