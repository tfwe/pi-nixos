# AGENTS.md — `~/pi-nixos`

Strict operating rules for coding agents working in `~/pi-nixos`. Grounded in `2026-12-03-pi-nixos-architecture-contract.md` and live Stage 0 verification (2026-12-04).

## 1. Hard Build & Deployment Rules

- **Remote build and deploy only (WSL2 `x86_64` -> Pi 4 `aarch64`):**
  ```bash
  nix develop --command nixos-rebuild switch --flake .#pi --target-host carlo@<TAILSCALE_IP_1> --sudo
  ```
- **Never run Nix builds natively on the Pi 4:** 3.7 GiB RAM will OOM or thrash the SD card.
- **No uncached kernels or packages:** Keep the cached mainline `nixpkgs` kernel (`boot.loader.generic-extlinux-compatible.enable = true`). Do **not** re-add `nixos-hardware.nixosModules.raspberry-pi-4` or any overlay/package that triggers `aarch64` QEMU compilation on WSL2.
- **Preserve `trusted-users`:** Always keep `nix.settings.trusted-users = [ "root" "@wheel" ];` in `hosts/pi/configuration.nix` or remote unsigned closure copies fail.
- **Stage new files before flake eval:** Nix flakes ignore untracked files. Run `git add <path>` before `nix eval`, `nix flake check`, or `nixos-rebuild`.
- **Credential boundary:** Keep `pi-nixos` and `gh` auth on WSL2. Do not install or store GitHub tokens on the Pi unless explicitly requested for on-Pi coding lanes.
- **Git identity:** Use `tfw_e <93735375+tfwe@users.noreply.github.com>`. Never bypass pre-commit hooks with `--no-verify`.

## 2. Secret & Data Safety Rules

- **`sops-nix` only:** All secrets live encrypted in `secrets/pi.yaml` (keyed to `&admin_wsl` + `&host_pi` in `.sops.yaml`) and decrypt at runtime via `/etc/ssh/ssh_host_ed25519_key`.
- **Zero plaintext secrets:** Never commit API keys, Tailscale auth keys, OAuth tokens, `.env` files, or private keys—even temporarily.
- **Protect `/mnt/ssd`:** Never wipe, repartition, reformat, or enable `autoFormat` / destructive `disko` ops on the 256 GB Toshiba NVMe SSD (`/mnt/ssd`, 166 GB live PhotoPrism + Supermemory data). Only declare non-destructive `nofail` mounts and an RTL9210 USB-reset unit.
- **Preserve physical rollback:** Never touch the legacy Debian 13 SD card.

## 3. End-State Architecture Invariants

- **Immutable core vs. mutable skills:**
  - NixOS owns OS config, systemd units, `config.yaml`, `SOUL.md` (`<= 100` lines, ~3 KB), and read-only `skills-core/`.
  - Keep `skills.creation_nudge_interval: 0`.
  - Agent-editable domain skills live exclusively in `/var/lib/hermes/skills-mutable/` as a Git repo with mandatory auto-commit, 1-line rationale, mechanical ref check, and 30-day unused archive cap.
- **Budget, routing & context ceilings:**
  - Paid API spend circuit breaker: `$7/mo` warning, `$10/mo` hard cutoff (auto-fallback to free-only OpenRouter routes).
  - Reserve Google AI Pro (`agy`) strictly for multi-file detached coding lanes (`lane-run.sh`) and outbound correspondence—never routine internal chat replies.
  - Drop `claude-opus-5-5-medium` from `agy` roles; never default `delegation.model` to paid `openai-main/gpt-6-luna`.
  - Enforce `file_read_max_chars <= 20000`, `tool_output.max_bytes <= 12000`, compaction at 50K–60K tokens backed by `context-breaker`.
- **Outbound safety:**
  - WhatsApp is structurally read-only (`armReadOnlyGuard`).
  - Gmail is draft-only (thread drafts; human reviews and sends).
- **Project-local rules:** Project-specific coding rules, skills, and `check.sh` gates live in each project's `.agents/` directory—never in global Pi Hermes or `skills-core/`.
- **Supermemory (`:6767`) operational guardrails:**
  - Single shared container `drive-ai-memory` sourced from `/home/carlo/.config/supermemory/client.env` (never hardcoded or printed).
  - Keep `server.env` mode `600` with bare `KEY=VALUE` (no `export`).
  - Never run vendor `install.sh` (installs to SD card and triggers dual-store refusal); never restart `supermemory.service` while a memory-agent workflow is in flight.
  - Career SOT remains `/home/carlo/resume/facts.yaml`.
- **Keep vs. Cut (do not reintroduce):**
  - Keep only 3 plugins: `dispatch-envelope-gate`, `context-breaker`, `advanced-delegation`.
  - Active services (8): `hermes-gateway`, `hermes-dashboard`, `antigravity-cli-daemon`, `supermemory`, `digest-board`, `jobsearch-serve`, `whatsapp-spike-listener`, `photoprism`.
  - Active timers (6): `ai-mem-ingest`, `ai-mem-publish`, `supermemory-backup`, `resume-drive-sync`, `hermes-watchdog`, `hermes-state-snapshot`.
  - Never reintroduce `writer-route-gate`, `claim-gate-hook`, `sync.sh`, `hermes-unit-guard`, `hermes-prompt-sync.py`, `hermes-watchdog-bind.py`, retired `gemini-app` shims, the Writer weekly report cron, or `delegation-live-stages.patch`.

## 4. Required Verification Gates (Before Push or Deploy)

1. **Stage new files:** Confirm `git status` has no untracked files meant for the flake.
2. **Verify `secrets/pi.yaml` is encrypted:** `grep -q "^sops:" secrets/pi.yaml`.
3. **Evaluate flake on WSL2:**
   ```bash
   nix eval .#nixosConfigurations.pi.config.system.build.toplevel.drvPath
   ```
4. **Audit diff:** Check `git diff --cached` for plaintext secrets, destructive `/mnt/ssd` options, or accidental removal of `trusted-users`.
