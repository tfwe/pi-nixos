# pi-nixos

**A self-hosted personal AI assistant and home server on a Raspberry Pi 4B, built
declaratively with NixOS on a desktop PC and deployed atomically over Tailscale.**

Hand-maintained home servers drift silently until an OS update or power cut breaks
something subtle. `pi-nixos` replaces fragile pet-server config with a reproducible NixOS
build where every past outage is turned into an automated check that prevents regressions.

> **Scope & Non-Goals:** `tfwe/pi-nixos` is a single-node personal production homelab and
> reference architecture pinned to a Raspberry Pi 4B, a 256 GB NVMe SSD, and a WSL2 PC—study
> its hardening patterns and failure ratchets rather than treating it as a drop-in starter kit.

## What Runs on the Pi

- **Personal AI assistant:** Runs Hermes over Telegram for daily questions, task tracking,
  and dispatching bounded coding tasks to the desktop PC over a locked-down SSH bridge.
- **Private long-term memory:** Indexes notes and repo docs locally on an attached NVMe SSD
  (Supermemory), publishes a readable view to Google Drive, and uploads client-side
  encrypted backups every 6 hours.
- **Calm inbox & job tracker:** Summarizes WhatsApp messages strictly read-only, drafts Gmail
  replies without ever sending them, and serves a private job-search tracker over Tailscale.
- **Photos, files & smart lights:** Hosts 166 GB of personal photos (PhotoPrism) and
  Tailscale-only file shares (Samba) off the SSD, runs scheduled smart-light routines
  (Govee), and wakes the desktop PC on demand.
- **Zero-token self-monitoring:** Runs automated health, HTTP, and disk checks, auto-recovers
  services on SSD remount, snapshots agent-authored skills into Git so bad edits revert
  cleanly, and trips API spend alerts at $7/$10 per month.

## Two-Host Architecture

The 3.7 GiB Raspberry Pi 4B never compiles Nix packages or runs heavy builds. An `x86_64`
WSL2 workstation runs every static check and test, cross-builds the `aarch64` system image
using the cached mainline Linux kernel, and deploys atomically over Tailscale—keeping the OS
core, prompt rules, and core skills immutable while isolating agent-authored skills in a
separate Git-revertible folder.

![The Two-Host Appliance: WSL2 x86_64 workstation building and atomically deploying over Tailscale to a 24/7 Raspberry Pi 4B](docs/assets/topology-overview.png)

## How It Stays Safe

![Defense in Depth: Four independent layers protecting a public NixOS repo and an always-on AI agent](docs/assets/safety-layers.png)

- **Hard OS & network boundaries:** Secrets stay encrypted in Git and decrypt only at
  runtime via `sops-nix` + `age`, services run under dedicated unprivileged user accounts with
  read-only OS isolation, inbound traffic is restricted to an explicit Tailscale allowlist
  with tailnet-only service binds, backups are encrypted client-side before leaving the Pi,
  workstation dispatch uses an allowlisted SSH bridge with zero secret access, and WhatsApp
  and Gmail integrations are locked read-only and draft-only in service environments.
- **Soft operational guardrails:** Runtime plugin hooks, output truncation caps, and command
  denylists curb accidental token burn without wedging normal use (`context-breaker` fails
  closed on spend-breaker errors, while other runtime hooks fail open); **provider-side
  billing caps** remain the true hard spending limit.

See [SECURITY.md](SECURITY.md) for the full threat model and Tier-1/Tier-2 secret policy.

## 3 Real Hardware & Linux War Stories

1. **A USB reset script that accidentally broke SSH logins:** An early-boot NVMe enclosure
   reset script did not opt out of systemd's default boot dependencies. Systemd spotted a
   startup loop and silently dropped the service that sets up password-check binaries,
   breaking SSH after reboot. Fixed by opting the unit out of default dependencies and locking
   the check into Nix evaluation tests.
2. **Unlocking an encrypted memory store after an OS wipe:** Moving from Debian to NixOS gave
   the Pi a fresh machine ID, locking out the existing 13.1 MB local Supermemory database
   (which derives its key from the host ID). Fixed by keeping NixOS's clean host ID and
   mounting the SOPS-encrypted legacy ID read-only into just that one service—recovering live
   data untouched.
3. **A 15-hour swap thrash that stayed "green":** A memory spike wedged Supermemory in
   uninterruptible sleep for 15+ hours—burning through 1.6 TB of swap reads—while systemd
   still reported the service active. Fixed by adding a real HTTP health probe to the watchdog
   and enabling memory-pressure OOM recovery so thrashing units restart automatically.

Every ratcheted incident and architectural choice lives in [docs/DECISIONS.md](docs/DECISIONS.md).

## Repository Map

```text
pi-nixos/
├── flake.nix                  # System flake + wired app flakes (govee-lights, digest-board, jobsearch-serve)
├── hosts/pi/                  # Pi 4B base OS, boot config, SSD mounts, swap, Samba, Tailscale
├── modules/                   # NixOS modules for Hermes, memory, comms, watchdogs, Govee & WoL
├── skills-core/               # Immutable NixOS-managed core agent skills
├── scripts/                   # CI gate (check.sh), PR diff reviewer, trace/golden evals & WSL2 bridge
├── tests/                     # Nix eval invariants, isolation, watchdog & behavioral test suites
├── secrets/pi.yaml            # SOPS + age encrypted Tier-1 secrets (never plaintext)
└── docs/                      # Append-only ADR ledger (DECISIONS.md), app-flake specs & diagrams (assets/)
```

## Deep Dive Docs

| Document | What You'll Find |
| :--- | :--- |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Living Constitution: topology, custody boundaries & active scope |
| [SECURITY.md](SECURITY.md) | Threat model, Tier-1/Tier-2 secrets & hard vs. soft guardrails |
| [OPERATIONS.md](OPERATIONS.md) | WSL2 deploy, rollback, SOPS secrets & inspection runbook |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Full append-only ADR ledger of every ratcheted incident |
| [CONTRIBUTING.md](CONTRIBUTING.md) | PR-gated workflow & repository provenance |
| [AGENTS.md](AGENTS.md) | Machine-facing guardrails & routing rules for coding agents |

Built with [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent), [NixOS](https://nixos.org), [sops-nix](https://github.com/Mic92/sops-nix), and [Tailscale](https://tailscale.com).
Released under the [MIT License](LICENSE).
