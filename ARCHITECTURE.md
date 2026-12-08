# ARCHITECTURE.md — `pi-nixos`

System topology, design philosophy, and binding architectural decisions (ADRs) for the Raspberry Pi 4B NixOS agent server. Grounded in `2026-12-03-pi-nixos-architecture-contract.md` and live Stage 0 verification (2026-12-04).

## 1. Design Philosophy

One front-door personal assistant (Pi Hermes + Supermemory) serving two real goals while eliminating config drift and cognitive overwhelm:

1. **Career & portfolio engineering:** Detached repo-local `agy` coding lanes (`lane-run.sh`), verified portfolio repos, and `~/resume/facts.yaml` as single career source of truth.
2. **Personal notification filter & correspondence:** Daily action digest, structurally read-only WhatsApp summaries (`armReadOnlyGuard`), and draft-only Gmail threads (human reviews and sends).

Core principle: **immutable OS/core vs. reversible self-improvement.** NixOS owns OS config, systemd units, `config.yaml`, lean `SOUL.md` (`<= 100` lines), and read-only `skills-core/`. Agent-editable domain skills live exclusively in `/var/lib/hermes/skills-mutable/` as a Git repo with auto-commit, 1-line rationale, mechanical ref check, and a 30-day unused archive cap for clean `git revert` rollback.

## 2. Topology & Custody Boundaries

```text
Ubuntu WSL2 Laptop (3.7 GiB, x86_64) + PC Build Host (16c / 23 GiB RAM)
  ├── Control plane: Determinate Nix + qemu-user-binfmt + gh auth + sops/age operator key
  ├── Git remote: private GitHub repo (pi-nixos)
  └── Remote deploy from pc (nixos-rebuild --target-host --sudo over Tailscale)
        │
        ▼
Raspberry Pi 4B Rev 1.5 (pi, aarch64, 3.7 GiB RAM)
  ├── OS disk: 58 GB SD card (NixOS 26.11, ext4 NIXOS_SD, zramSwap 1.8G zstd)
  ├── Secrets: sops-nix decrypts secrets/pi.yaml via /etc/ssh/ssh_host_ed25519_key -> /run/secrets/
  ├── Data disk: 256 GB Toshiba NVMe SSD in RTL9210 USB enclosure (/mnt/ssd, nofail)
  │     └── 166 GB live PhotoPrism + Supermemory data
  ├── Memory hub: Supermemory (:6767, container drive-ai-memory) <-> Google Drive AI-Memory/
  └── Agent & services: hermes-gateway (Telegram), hermes-dashboard (0.0.0.0:9119, basic auth), photoprism (:2342), samba-smbd, watchdogs
```

## 3. Active Decisions & Rejected Alternatives (ADRs)

Do not resurrect rejected alternatives unless an explicit new decision supersedes the row below.

| ID | Decision | Why | Rejected Alternative(s) | Enforcement |
| :--- | :--- | :--- | :--- | :--- |
| **D-01** | Build `aarch64-linux` closures on WSL2 `x86_64` and deploy via `nixos-rebuild switch --target-host --sudo` with `trusted-users = [ "root" "@wheel" ]` | Pi 4 has 3.7 GiB RAM (Debian baseline used 1.8 GiB swap); native builds OOM or thrash the SD card. `--use-remote-sudo` is deprecated in 26.11. | Native Pi builds; Nix `pkgsCross` cross-compilation (too brittle across packages) | `./scripts/check.sh` checks `trusted-users` |
| **D-02** | Use cached mainline `nixpkgs` kernel + `boot.loader.generic-extlinux-compatible` | Boots Pi 4B headless over Ethernet cleanly and pulls 100% prebuilt binaries from `cache.nixos.org`. | `nixos-hardware.nixosModules.raspberry-pi-4` (pins downstream `linux-rpi` that misses cache and triggers multi-hour QEMU compiles) | `./scripts/check.sh` blocks `nixos-hardware` import |
| **D-03** | Manage secrets with `sops-nix` + `age` (`secrets/pi.yaml`) | Scales cleanly to 10+ Stage 1–3 service secrets in one encrypted YAML file with `sops.templates` for `.env`/config rendering; key names stay diffable in Git. | `agenix` (file-per-secret sprawl, manual `.env` glue); plaintext `.env` files | `./scripts/check.sh` verifies `^sops:` header + scans for plaintext keys |
| **D-04** | Immutable NixOS core (`config.yaml`, `SOUL.md <= 100 lines`, `skills-core/`, `creation_nudge_interval: 0`) + Git-backed `/var/lib/hermes/skills-mutable/` | Live Pi audit showed ~1:1 skill auto-patch churn (174 patches / 211 uses) and a 24 KB `SOUL.md` burning tokens. | Unbounded mutable `~/.hermes/` home | Code review & Stage 2 Nix module assertions |
| **D-05** | `$7/mo` warn / `$10/mo` hard API spend circuit breaker; `agy` strictly for multi-file coding lanes & outbound correspondence; cheap Flash/free model for Pi parent | Live audit showed Hopscotch burning ~$3.20–$3.42/day driven by marathon threads, 24 KB `SOUL.md`, `file_read_max_chars: 100000`, and `delegation.model` on paid `gpt-6-luna`. `claude-opus-5-5-medium` failed 7/9 calls. | Uncapped paid APIs; routing internal chat to `agy`; `claude-opus-5-5-medium`; `openai-main/gpt-6-luna` | Stage 2 `modules/watchdogs.nix` + `modules/hermes.nix` |
| **D-06** | Structurally read-only WhatsApp (`armReadOnlyGuard`) and draft-only Gmail | Strict human-in-the-loop safety for all external messages. | Autonomous outbound WhatsApp/Gmail sending | Stage 3 `modules/comms.nix` |
| **D-07** | Project-specific rules, skills, and `check.sh` live in each repo's `.agents/` (not global Pi Hermes) | Prevents cross-project prompt bloat and context rot. | Stuffing repo-specific skills into global Hermes home | Repo boundary discipline |
| **D-08** | Supermemory (`:6767`) uses single container `drive-ai-memory` + Drive `AI-Memory/published/` 6-file projection | Self-hosted `supermemory-server` (`server-v0.0.9`, binary on `/mnt/ssd/supermemory/bin/`) has no MCP endpoint; Drive projection exposes memory cleanly to web clients. | Public OAuth 2.1 MCP tunnel; vendor `install.sh` (installs to SD card, triggers dual-store refusal) | Stage 1 `modules/memory.nix` (keep `server.env` mode `600` bare `KEY=VALUE`; never restart mid-workflow) |
| **D-09** | 4-stage spare-SD bring-up; keep Debian 13 SD untouched and `/mnt/ssd` unplugged until Stage 0 is green | Zero-downtime physical rollback and zero risk to 166 GB live NVMe data. | In-place OS wipe; destructive `disko` / `autoFormat` on `/mnt/ssd` | `./scripts/check.sh` blocks `autoFormat` on `/mnt/ssd` |
| **D-10** | Enforce tailnet-only `services.samba` via `openFirewall = false` + `trustedInterfaces = [ "tailscale0" ]` + `hosts allow = 100.64.0.0/10` (without `bind interfaces only = yes`) | Samba 4.25 skips `tailscale0` (`POINTOPOINT`, non-broadcast TUN) during interface enumeration and panics with `Could not bind to any sockets` when `bind interfaces only = yes` is set. | `bind interfaces only = yes` on `tailscale0`; `services.samba.openFirewall = true` | `./scripts/check.sh` blocks `openFirewall = true` and `bind interfaces only = yes` |
| **D-11** | Enable `programs.nix-ld.enable = true` for `/mnt/ssd/supermemory/bin/supermemory-server` | The prebuilt `supermemory-server-linux-arm64` binary requires `/lib/ld-linux-aarch64.so.1` and fails on stock NixOS with `stub-ld`. `nix-ld` runs it unmodified on `/mnt/ssd` without vendor `install.sh` or `patchelf` mutation. | Running vendor `install.sh` to SD card; mutating `/mnt/ssd/supermemory/bin/` with `patchelf` | `./scripts/check.sh` verifies `programs.nix-ld.enable = true` in `modules/memory.nix` |
| **D-12** | Bind-mount legacy Debian `/etc/machine-id` read-only into `supermemory.service` (`BindReadOnlyPaths`) | `supermemory-server` encrypts `/mnt/ssd/supermemory/data/data` with a key derived from `/etc/machine-id`; NixOS's fresh machine-id caused `Could not unlock local storage`. Per-service `BindReadOnlyPaths` unlocks the 13.1 MB SSD store non-destructively without altering host `/etc/machine-id`. | Wiping `/mnt/ssd/supermemory/data`; changing NixOS host `/etc/machine-id` | `./scripts/check.sh` verifies `BindReadOnlyPaths` in `modules/memory.nix` |
| **D-13** | Set `unitConfig.DefaultDependencies = false;` on `rtl9210-usb-reset.service` (and any unit ordered `before = [ "local-fs-pre.target" ]`) | Without `DefaultDependencies = false;`, systemd adds implicit `After=sysinit.target basic.target`, creating a `sysinit.target` ordering cycle that deletes `suid-sgid-wrappers.service` at boot—removing `/run/wrappers/bin/unix_chkpwd` and breaking SSH PAM (`pam_unix(sshd:account): helper binary execve failed`). | Leaving `DefaultDependencies=yes` on `local-fs-pre.target` services | `./scripts/check.sh` verifies `DefaultDependencies = false;` in `hosts/pi/configuration.nix` |
| **D-14** | Expose `supermemory_list` in `local-supermemory` plugin and route Hermes memory queries exclusively through native plugin tools (never `sm-search` CLI or `/proc/*/environ`) | Hermes terminal subshells intentionally do not carry `SUPERMEMORY_API_KEY`; instructing `sm-search --list` caused `401 Unauthorized`, 8-minute REST probing, and `/proc/<pid>/environ` scraping. | Injecting `SUPERMEMORY_API_KEY` into terminal subshells; keeping `sm-search` in `SOUL.md` / `skills-core/supermemory/SKILL.md` | `./scripts/check.sh` verifies `TOOL_LIST` in `provider.py` and blocks `sm-search` in Hermes prompt/skill files |
| **D-15** | Expose read-only `wake-pc --status` and set `sops.templates."wake-pc.env"` to `carlo:hermes` `0440` | Hermes runs with `NoNewPrivileges=true` (blocking `sudo`/SUID); `0400 carlo` locked `hermes` out of `wake-pc` and forced `tailscale status` guessing. Reusing the existing `hermes` group keeps `wake-pc.env` SOPS-managed and out of Git with zero extra daemon complexity. | Keeping `0400 carlo` (breaks Hermes `wake-pc`); granting `hermes` sudo; adding a privileged Unix socket daemon | `./scripts/check.sh` verifies `--status` and `group = "hermes"` / `mode = "0440"` in `modules/wol.nix` |
| **D-16** | Disable USB autosuspend on VIA VL805 (`2109:3431`) and RTL9210 (`0bda:9210`) via `services.udev.extraRules`, set `usb-storage.quirks=0bda:9210:u`, order `hermes-gateway`/`hermes-dashboard` after `supermemory.service`, and wire zero-token `OnFailure=watchdog-alert@%n.service` Telegram alerts on `hermes-watchdog` | Mainline NixOS dropped `/mnt/ssd` mid-run (`usb 1-1.1` error `-71`/`-110` wedge) without the Debian 13 no-autosuspend udev rule, cascading into `supermemory` `SIGBUS`/`SIGKILL` while `hermes-watchdog` only logged to journald. | Relying solely on boot-time `rtl9210-usb-reset`; journald-only watchdog failures; LLM-token watchdog alerts | `./scripts/check.sh` verifies udev rules, UAS quirk, Hermes `supermemory.service` ordering, and `OnFailure=watchdog-alert@%n.service` |
| **D-17** | Use a strict `json_schema` + native `tool_calls` model (`nvidia/nemotron-3-ultra-550b-a55b:free`) for `supermemory_openai_model` and set `TimeoutStopSec = 60;` on `supermemory.service` | `google/gemma-4-31b-it:free` ignored strict `json_schema`, returned `tool_calls=False`, and triggered a 60s Rivet retry storm (`Provider returned error`) that rewrote the 18.6 MB PGlite snapshot to 5.3 GB in 3h44m; `TimeoutStopSec = 30` also caused `SIGKILL` mid-flush during slow failed attempts (~38–41s). | `google/gemma-4-31b-it:free` on OpenRouter; `TimeoutStopSec = 30` on `supermemory.service` | `./scripts/check.sh` verifies `TimeoutStopSec = 60;` in `modules/memory.nix` |
| **D-18** | Switch `supermemory_openai_model` to paid `openai/gpt-oss-20b`, add `/v3/search` chunk fallback to `local-supermemory` and `sm-search`, and enforce `<= 2400`-byte auto-chunking + failed-doc detection in `ai-mem-ingest.py` | `:free` OpenRouter endpoints (`nemotron-3-ultra-550b-a55b:free`) caused 25+ `Provider returned error` retries and 39–101s/doc latency; Rivet's ~15m memory-agent cadence left newly embedded docs invisible to `/v4/search`-only recall; oversized `> 2.5 KB` notes silently stuck in `status: failed`. | Keeping `:free` OpenRouter models; `/v4/search`-only recall; unbounded single-POST Drive ingest | `./scripts/check.sh` verifies `/v3/search` fallback in `provider.py` and `modules/memory.nix` plus `MAX_DOC_BYTES` and `check_failed_supermemory_docs` in `ai-mem-ingest.py` |

## 4. Target Scope: Keep vs. Cut (Stages 1–3)

- **Active services (8):** `hermes-gateway`, `hermes-dashboard`, `antigravity-cli-daemon`, `supermemory`, `digest-board`, `jobsearch-serve`, `whatsapp-spike-listener`, `photoprism`.
- **Active timers (6):** `ai-mem-ingest`, `ai-mem-publish`, `supermemory-backup`, `resume-drive-sync`, `hermes-watchdog`, `hermes-state-snapshot`.
- **Keep plugins (3):** `dispatch-envelope-gate` (active routes + `agy-run`), `context-breaker`, `advanced-delegation`.
- **Context ceilings:** `SOUL.md <= 100` lines (~3 KB), `file_read_max_chars <= 20000`, `tool_output.max_bytes <= 12000`, compaction at 50K–60K tokens.
- **Cut permanently (do not reintroduce):** `writer-route-gate`, `claim-gate-hook`, `sync.sh` manual whitelist, `hermes-unit-guard`, `hermes-prompt-sync.py`, `hermes-watchdog-bind.py`, retired `gemini-app` shims, Writer weekly report cron, `delegation-live-stages.patch`.
