# pi-nixos

Declarative NixOS flake for a Raspberry Pi 4B front-door personal assistant (Hermes + Supermemory), built on Ubuntu WSL2 and deployed remotely.

## Purpose & Scope

Replaces hand-maintained Debian state with an immutable, reproducible OS and service configuration serving two goals:

1. **Career & portfolio engineering:** Detached repo-local `agy` coding lanes (`lane-run.sh`), verified portfolio repos, and `~/resume/facts.yaml` as single career source of truth.
2. **Personal notification filter & correspondence:** Daily action digest, structurally read-only WhatsApp summaries (`armReadOnlyGuard`), and draft-only Gmail threads (human reviews and sends).

Project-specific coding rules, skills, and `check.sh` gates live inside each project's `.agents/` directory—never in the global Pi Hermes home.

## Verified Live State (2026-12-09)

Stage 3.2 48h burn-in (#7) is underway.

| Component | Verified State |
| :--- | :--- |
| Hardware | Raspberry Pi 4 Model B Rev 1.5, 3.7 GiB RAM, `aarch64` |
| OS | NixOS 26.11 (cached mainline `nixpkgs` kernel; no `nixos-hardware` kernel compile) |
| OS Storage | 58G SD card (`/dev/mmcblk0p2` / `NIXOS_SD`, ~52G free) |
| Data Storage | 256 GB Toshiba NVMe SSD in RTL9210 USB enclosure mounted at `/mnt/ssd` (`nofail`, `rtl9210-usb-reset` with `DefaultDependencies=false`) |
| Memory / Swap | `zramSwap` active (`1.8G`, `zstd`, 50% RAM) |
| Network | Tailscale active (hostname `pi`) |
| Secrets | `sops-nix` + `age` using `/etc/ssh/ssh_host_ed25519_key` (includes `hermes_env` -> `/var/lib/hermes/.env`) |
| Active Services | `supermemory` (`:6767`), `samba-smbd` (tailnet-only), `hermes-gateway` (Telegram connected), `hermes-dashboard` (`0.0.0.0:9119`, tailnet-only + basic auth), `photoprism` (`0.0.0.0:2342`, `/mnt/ssd/photos`), **0 failed units** |
| Active Timers | `api-spend-breaker`, `hermes-watchdog`, `hermes-state-snapshot`, `hermes-trace-eval`, `ai-mem-ingest`, `ai-mem-publish`, `supermemory-backup`, `resume-drive-sync` |
| Gated Units (`ConditionPathExists`) | `antigravity-cli-daemon`, `whatsapp-spike-listener`, `digest-board`, `jobsearch-serve`, `resume-drive-sync` (awaiting user-home script migration) |
| Control Plane / Build Host | PC (WSL2, 16 cores / 23 GiB RAM, `x86_64`, git/`gh` auth, `sops`/`age`, Determinate Nix + `qemu-user-binfmt` for `aarch64-linux` builds/deploys) |

## 4-Stage Rollout Plan

- **Stage 0 — Base OS & Deploy Pipeline (Complete):** NixOS 26.11 on 58G SD card, SSH, Tailscale, `zramSwap`, `sops-nix`, remote deploy. Legacy Debian 13 (trixie) SD card kept untouched as physical rollback.
- **Stage 1 — SSD, SMB & Memory Hub (Complete):** `/mnt/ssd` mounted (`nofail` + `rtl9210-usb-reset`), tailnet-only `samba-smbd`, local `supermemory` (`:6767`), and `ai-mem-ingest` / `ai-mem-publish` / `supermemory-backup` timers live.
- **Stage 2 — Hermes Managed Mode & Guardrails (Complete):** `hermes-gateway` (Telegram connected), `hermes-dashboard` (`0.0.0.0:9119`, tailnet-only + basic auth), `SOUL.md` (37 lines, `<= 100`), read-only `skills-core/`, Git-backed `/var/lib/hermes/skills-mutable/`, 4 active plugins (`dispatch-envelope-gate`, `context-breaker`, `advanced-delegation`, `local-supermemory`), `sops-nix` `/var/lib/hermes/.env`, `antigravity-cli-daemon` unit (`ConditionPathExists`-gated), and `$7/mo` warn / `$10/mo` hard `api-spend-breaker` live.
- **Stage 3 — Comms, Watchdogs & Cutover (In Progress — 3.1 + watchdogs live):** `photoprism` live on `/mnt/ssd/photos`; `whatsapp-spike-listener` (`WHATSAPP_READ_ONLY=1`, `ARM_READ_ONLY_GUARD=1`), `digest-board` (`GMAIL_MODE=draft-only`), `jobsearch-serve`, and `resume-drive-sync` declared (`ConditionPathExists`-gated); `hermes-watchdog` & `hermes-state-snapshot` live. Remaining for `#7`: stage user-home scripts, verify clean cold reboot + 48h burn-in under `$10/mo` (underway as of 2026-12-09), and retire Debian 13 SD card.

## 4-Layer Agent Harness

Self-improvement is bounded by four layers:

1. **Learn:** Lean `SOUL.md` (37 lines, `<= 100` cap), immutable NixOS-managed `skills-core/`, and Git-backed `/var/lib/hermes/skills-mutable/` with auto-commit, 1-line rationale, and a 30-day archive cap for clean `git revert` rollback.
2. **Guard:** systemd mount-namespace sandboxing on agent and comms units (D-24/D-34), `$7/mo` warn / `$10/mo` hard `api-spend-breaker`, `context-breaker` plugin, Ruff flake8-bandit SAST (D-36), structurally read-only WhatsApp, and draft-only Gmail.
3. **Review:** `scripts/review-diff.sh` static cross-file PR diff gate (ADR numbering, unit coverage, Tier-1 leak scan) plus opt-in fresh-context semantic review.
4. **Score:** `scripts/eval-hermes-traces.py --trend-days` scorecard trend diffing (D-37), `scripts/bench-hermes-golden.py` 20-case Tier-2-safe golden replay, and `scripts/verify-pi-ui.py --vision` opt-in multimodal UI grading (D-38).

## Repository Layout

```text
~/pi-nixos/
├── flake.nix                  # Pins nixpkgs (nixos-26.11), sops-nix, hermes-agent
├── flake.lock                 # Locked flake inputs
├── .sops.yaml                 # age public keys (WSL2 operator + Pi ed25519 host key)
├── secrets/pi.yaml            # SOPS-encrypted secrets
├── hosts/pi/configuration.nix # Pi 4B base, extlinux, /mnt/ssd, zramSwap, Samba, Tailscale, sops-nix
├── modules/
│   ├── ai-mem/                # Python ingest/publish/backup scripts for Supermemory
│   ├── hermes/                # Lean SOUL.md (37 lines) & 4 active plugins
│   ├── memory.nix             # Supermemory (:6767) + ai-mem & backup timers
│   ├── hermes.nix             # Hermes Managed Mode (gateway, dashboard, skills-core, skills-mutable)
│   ├── watchdogs.nix          # agy daemon, $7/$10 api-spend-breaker, hermes-watchdog, state-snapshot, trace-eval
│   └── comms.nix              # Read-only WhatsApp, digest-board, jobsearch-serve, PhotoPrism, resume sync
├── skills-core/               # Immutable NixOS-managed core skills
├── scripts/
│   ├── check.sh               # Pre-commit & pre-deploy invariant + nix eval gate
│   ├── eval-hermes-traces.py  # Zero-token offline Layer 4 trace grader + --trend-days scorecard diffing
│   ├── bench-hermes-golden.py # 20-case Tier-2-safe golden behavioral replay benchmark
│   ├── review-diff.sh         # Static cross-file PR diff review gate
│   └── verify-pi-ui.py        # WSL2/PC headless-browser smoke & screenshot check for Pi web UIs (--vision opt-in)
├── tests/                     # Unit & Layer 4 behavioral/contract eval suites + committed golden baselines (tests/baselines/)
├── README.md                  # Human overview & operations
├── ARCHITECTURE.md            # Topology & binding ADRs (D-01..D-38)
├── AGENTS.md                  # Strict machine-facing rules for coding agents
├── LICENSE                    # MIT
├── SECURITY.md                # Vulnerability reporting & Tier-1/Tier-2 data classification
└── CONTRIBUTING.md            # Contribution guidelines
```

## WSL2 Operations

Run all commands from `~/pi-nixos` in Ubuntu WSL2 (never run Nix builds on the Pi):

```bash
# Deploy to Pi over Tailscale
nix develop --command nixos-rebuild switch \
  --flake .#pi \
  --target-host pi \
  --sudo

# Stage without changing default boot entry (reverts on reboot)
nix develop --command nixos-rebuild test \
  --flake .#pi \
  --target-host pi \
  --sudo

# Edit encrypted secrets
nix develop --command sops secrets/pi.yaml

# Re-encrypt after changing keys in .sops.yaml
nix develop --command sops updatekeys secrets/pi.yaml

# Golden behavioral replay benchmark (offline dry-run gate; committed Tier-2-safe baselines in tests/baselines/)
python3 scripts/bench-hermes-golden.py --dry-run --strict

# Headless-browser smoke & screenshot check for Pi web UIs (WSL2/PC only; requires local playwright + chromium)
PI_UI_HOST=<pi-tailnet-host> PI_UI_HERMES_USER=<user> PI_UI_HERMES_PASS=<pass> python3 scripts/verify-pi-ui.py
```

## Rollback & Key-Backup Rules

- **Generation rollback:** `ssh pi sudo nixos-rebuild switch --rollback` (or pick the previous generation at boot).
- **Physical rollback:** Keep the Debian 13 SD card untouched until Stage 3 runs 48h green.
- **Offline key backups (outside Git):**
  1. WSL2 operator `age` key: `~/.config/sops/age/keys.txt`
  2. Pi SSH host key: `/etc/ssh/ssh_host_ed25519_key`
- **Never commit** plaintext secrets, `.env` files, or private keys.

## Workflow

GitHub Issues (`gh issue list`) is the single tracker for what is done vs. remaining. Never edit `/etc/*` or systemd units live on the Pi without committing to this repo.

Start every new AI session with:
> Read `AGENTS.md` and `ARCHITECTURE.md`. We are working **only** on Issue `#N` (`<1-line goal>`). Acceptance check: `<exact ssh command>`. Do not touch unrelated modules; run `./scripts/check.sh` before finishing.

## License, Security & Contributing

- [LICENSE](LICENSE) — MIT
- [SECURITY.md](SECURITY.md) — vulnerability reporting and Tier-1/Tier-2 data classification
- [CONTRIBUTING.md](CONTRIBUTING.md) — how to contribute
