# pi-nixos

**A declarative NixOS control plane and 4-layer bounded-autonomy agent harness for a Raspberry Pi 4B, built remotely on `x86_64` and deployed over Tailscale.**

`pi-nixos` turns a 3.7 GiB RAM Raspberry Pi 4B into a reproducible, low-cost, always-on personal assistant and homelab hub ([NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) + self-hosted Supermemory + sandboxed personal services). Instead of treating an autonomous agent host as a pet server with hand-edited dotfiles and unbounded prompt state, `pi-nixos` enforces a strict separation between an **immutable NixOS core** and **reversible, Git-backed self-improvement**, guarded by kernel sandboxing, API spend circuit breakers, offline behavioral replay benchmarks, and 40 mechanically ratcheted Architecture Decision Records (`D-01..D-40`).

## 1. The Engineering Problem

Running a persistent AI agent on edge hardware exposes failure modes that rarely surface in short-lived chat sessions:

- **Prompt and skill entropy:** Production telemetry from the legacy Debian host revealed ~1:1 skill auto-patch churn (174 edits across 211 uses) and a 24 KB `SOUL.md` system prompt burning token budget on every turn (`D-04`).
- **Runaway token and API spend:** Marathon threads (100–575 messages, up to 10.3M tokens/session, 835 compactions in 14 days), unbounded tool outputs (`file_read_max_chars: 100000`), and paid delegation defaults drove ~$3.20–$3.42/day in unbudgeted API spend, while a 513k-token compaction failure showed that stalled compression loops can keep re-billing (`D-05`, `D-39`).
- **Silent host drift and storage fragility:** Hand-maintained systemd units, upstream permission resets (`0700` breaking cross-service sync silently), and USB-NVMe autosuspend wedges caused cascading failures without operator alerts (`D-16`, `D-20`, `D-22`).
- **Over-privileged agent execution:** Giving an LLM agent shell access on the same host as personal photos, local memory stores, and messaging accounts creates an unacceptable blast radius without kernel-level filesystem isolation and structural write guards (`D-06`, `D-24`, `D-34`).

### Core Architectural Thesis

1. **Immutable OS core vs. reversible self-improvement:** NixOS owns the kernel, packages, systemd units, `config.yaml`, lean `SOUL.md` (`<= 100` lines; currently 41 lines), and read-only `skills-core/`. Agent-authored domain skills live exclusively in a Git-backed `/var/lib/hermes/skills-mutable/` repository with mechanical linting, auto-commits, and a 30-day `.archive/` retention cap so any regression rolls back via `git revert` (`D-04`, `D-22`, `D-31`).
2. **Ratchet-driven reliability:** Every production failure mode discovered during bring-up and burn-in is closed with two artifacts in the same commit: one binding ADR row in `ARCHITECTURE.md` (`D-01..D-40`) and one mechanical assertion in `scripts/check.sh` (evaluated via `nix eval --json --apply` and static/unit checks).
3. **Zero-secret public-by-default hygiene:** All credentials, network identifiers, and personal metadata live exclusively in `sops-nix` + `age` (`secrets/pi.yaml`) and are rendered at runtime via `sops.templates` or systemd `LoadCredential`, enforced mechanically by `net-id-guard` and full-history `gitleaks` in CI (`D-03`).

## 2. System Topology & Custody Boundaries

The Pi 4B is strictly a **declarative deployment target**—Nix closures are never built natively on its 3.7 GiB RAM (`D-01`). All evaluation, static analysis, `pytest` suites, and `aarch64-linux` builds execute on an `x86_64` Ubuntu WSL2 build host using Determinate Nix + `qemu-user-binfmt` and the cached mainline `nixpkgs` kernel (`D-02`), then deploy atomically over Tailscale.

![Two-Host Deployment Overview: WSL2 PC Build Host deploying atomically over Tailscale to Raspberry Pi 4B Runtime Host](docs/assets/topology-overview.jpg)

<details>
<summary>Detailed Service & Module Topology (Mermaid)</summary>

```mermaid
flowchart TB
    subgraph PC["WSL2 Build Host (x86_64, 16c / 23 GiB RAM)"]
        REPO["tfwe/pi-nixos Git Repo<br/>flake.nix + modules/*.nix"]
        GATE["Verification Gate<br/>check.sh + pytest + ruff/mypy/statix"]
        NIX["Determinate Nix + qemu-user-binfmt<br/>aarch64-linux closure build"]
        SOPS_OP["sops + age Operator Key<br/>encrypts secrets/pi.yaml"]
        REPO --> GATE --> NIX
        SOPS_OP -.-> REPO
    end

    subgraph PI["Raspberry Pi 4B Target (aarch64, 3.7 GiB RAM)"]
        OS["NixOS 26.11 (58 GB SD Card)<br/>extlinux + zramSwap 1.8G zstd"]
        SECRETS["sops-nix Runtime Decrypt<br/>/etc/ssh/ssh_host_ed25519_key -> /run/secrets/"]
        SSD["256 GB NVMe SSD (/mnt/ssd, nofail)<br/>RTL9210 USB quirk + no-autosuspend udev"]

        subgraph HERMES["Hermes Managed Mode (ProtectSystem=strict, ProtectHome=true)"]
            GW["hermes-gateway (Telegram) + hermes-dashboard (:9119)"]
            PLUGINS["4 Active Plugins<br/>context-breaker, dispatch-envelope-gate,<br/>advanced-delegation, local-supermemory"]
            SKILLS["Immutable skills-core/ +<br/>Git-backed skills-mutable/"]
            GW --- PLUGINS --- SKILLS
        end

        subgraph MEM["Local Memory Hub"]
            SM["Supermemory (:6767, nix-ld)<br/>BindReadOnlyPaths legacy machine-id"]
            DRIVE["ai-mem-ingest / publish / backup<br/>Google Drive AI-Memory/ projection"]
            SM <--> DRIVE
        end

        subgraph COMMS["Sandboxed Comms & Media (commsSandboxBase)"]
            WA["whatsapp-spike-listener (read-only)"]
            DB["digest-board (Gmail draft-only)"]
            PP["photoprism (:2342) + samba-smbd (tailnet-only)"]
        end

        subgraph WATCH["Watchdogs & Telemetry"]
            SB["api-spend-breaker ($7 warn / $10 hard)"]
            WD["hermes-watchdog + OnFailure watchdog-alert"]
            TE["hermes-trace-eval (daily SQLite scorecard + 7d regression alert)"]
        end

        OS --- SECRETS
        SECRETS -.-> HERMES
        SECRETS -.-> MEM
        SSD --- SM
        SSD --- PP
        HERMES <--> SM
        WATCH -.-> HERMES
    end

    NIX -- "nixos-rebuild test/switch --target-host pi --sudo (Tailscale)" --> OS
```

</details>

### Hardware & Storage Design Choices

- **Cached mainline kernel over `nixos-hardware`:** Importing `nixos-hardware.nixosModules.raspberry-pi-4` pins a downstream `linux-rpi` kernel that misses `cache.nixos.org` and triggers multi-hour QEMU builds. Using the mainline `nixpkgs` kernel with `boot.loader.generic-extlinux-compatible` boots headless cleanly from 100% prebuilt binary cache (`D-02`).
- **Non-destructive SSD adoption:** The 256 GB NVMe SSD carries 166 GB of live PhotoPrism and Supermemory data. It mounts with `nofail` (never `autoFormat`), disables USB autosuspend on both the VIA VL805 controller and RTL9210 bridge via udev rules, and applies `usb-storage.quirks=0bda:9210:u` (`D-09`, `D-16`).
- **Zero-migration binary compatibility:** Self-hosted `supermemory-server` runs unmodified off `/mnt/ssd` via `programs.nix-ld.enable = true` (`D-11`), while a per-service `BindReadOnlyPaths` mount supplies the legacy `/etc/machine-id` required to unlock its encrypted local store without altering the NixOS host identity (`D-12`).
- **Tailnet-only ingress:** Samba (`openFirewall = false`, `trustedInterfaces = [ "tailscale0" ]`, `hosts allow = 100.64.0.0/10`) and `hermes-dashboard` (`0.0.0.0:9119` with basic auth) are reachable exclusively over Tailscale—never exposed to the LAN or public internet (`D-10`).

## 3. The 4-Layer Agent Harness

Autonomous self-improvement is bounded by a closed four-layer loop-engineering harness (**Learn → Guard → Review → Score**), adapted from Google Cloud Tech's [*How Google engineers build production AI agent loops*](https://x.com/GoogleCloudTech/status/2129999268446400616) and extended for an edge NixOS host with kernel-level systemd mount-namespace sandboxing, live API spend circuit breakers, and ADR-to-`check.sh` ratchets.

![Bounded-Autonomy 4-Layer Control Loop: Learn, Guard, Review, Score](docs/assets/bounded-autonomy-loop.jpg)

| Layer | Responsibility | Key Mechanisms | Primary ADRs |
| :--- | :--- | :--- | :--- |
| **1. Learn** | Reversible skill evolution & session continuity | Lean `SOUL.md` (`<= 100` lines), immutable `skills-core/`, Git-backed `skills-mutable/` with path-triggered + 6h `hermes-state-snapshot` linting & 30d `.archive/` cap, session-start `active-task-checkpoints` injection | `D-04`, `D-22`, `D-28`, `D-31` |
| **2. Guard** | Kernel, financial, policy & SAST boundaries | `ProtectSystem=strict` + `ProtectHome=true` (Hermes) & `commsSandboxBase` (comms), `$7/$10` `api-spend-breaker` + runtime `free-only-openrouter` enforcement, `llm-arbiter` truncation/write-size gate, read-only WhatsApp / draft-only Gmail, `ruff` (with `S` SAST) / `mypy` / `shellcheck` / `statix` | `D-05`, `D-06`, `D-23`, `D-24`, `D-29`, `D-33`, `D-34`, `D-36`, `D-39` |
| **3. Review** | Decoupled cross-file, semantic & visual verification | `scripts/review-diff.sh` static PR invariant gate + opt-in read-only `--semantic` reviewer (JSON bounce-back, 1-retry cap, sticky CI comment), opt-in `--vision` Playwright UI grading (`scripts/verify-pi-ui.py`) | `D-26`, `D-30`, `D-38` |
| **4. Score** | Offline trace grading & behavioral replay | Daily zero-token `hermes-trace-eval` over WAL-mode `state.db` + `--trend-days` 7-day regression alerts, 20-case Tier-2-safe `bench-hermes-golden.py` suite (prompt-injection + multi-turn recovery) with committed baselines | `D-25`, `D-27`, `D-35`, `D-37`, `D-40` |

### Layer 1 — Learn (Bounded Self-Improvement)
- `hermes-state-snapshot.service` runs as `hermes:hermes` on both a rate-limited `systemd.path` watcher (`TriggerLimitBurst=3` / `30s`) and a 6-hour timer, serialized via `fcntl.flock` (`D-22`, `D-31`). Every mutable skill edit is mechanically linted before auto-commit, and skills untouched for 30 days (measured by `max(mtime, last_git_commit_ts)` to avoid `ext4 relatime` false refreshes) are moved into `.archive/` in a separate revertible commit.
- Active task checkpoints under `/var/lib/hermes/state/tasks/*.md` (14-day tmpfiles retention) are surfaced once at session start via `register_system_prompt_section` (`max_chars=1000`, `max_files=6`), preserving prompt-cache prefixes across subsequent turns (`D-28`).

### Layer 2 — Guard (Defense in Depth)
- **Kernel filesystem isolation:** `hermes-gateway` and `hermes-dashboard` run under `ProtectSystem = "strict"`, `ProtectHome = true`, and `PrivateTmp = true`, with explicit `ReadWritePaths = [ "/var/lib/hermes" ]` and `ReadOnlyPaths = [ "/var/lib/hermes-shared" "/etc/host-manifest.md" ]` (`D-24`). All five `modules/comms.nix` services share `commsSandboxBase` (`ProtectSystem = "strict"`, `ProtectHome = "read-only"`, `PrivateDevices = true`, `NoNewPrivileges = true`, `RestrictSUIDSGID = true`) with per-unit exact `ReadWritePaths` (`D-34`).
- **Financial & truncation circuit breakers:** `api-spend-breaker.service` queries OpenRouter's `/api/v1/key` monthly spend using systemd `LoadCredential`, sends rate-limited zero-token Telegram warnings at `$7/mo`, and trips `free-only-openrouter` mode at `$10/mo`—enforced at runtime by both `context-breaker` (`pre_llm_call`) and `dispatch-envelope-gate` (`pre_tool_call`) (`D-23`). For local `llm-arbiter` routes, `context-breaker` adds `max_tokens: 16384` headroom, nudges edits after >200-line turns or `finish_reason=length`, and bounces single-shot writes exceeding 150 lines or 6 KiB (`D-39`).
- **Structural human-in-the-loop comms:** WhatsApp ingestion is locked to `WHATSAPP_READ_ONLY=1` / `ARM_READ_ONLY_GUARD=1` and Gmail correspondence runs strictly in `GMAIL_MODE=draft-only` (`D-06`).
- **Static analysis & SAST:** Every PR runs `ruff` (including `flake8-bandit` `S` security rules), `mypy`, `shellcheck`, `statix`, `py_compile`, and single-call `nix eval --json --apply` NixOS invariant assertions (`D-21`, `D-29`, `D-33`, `D-36`).

### Layer 3 — Review (Author-Independent Verification)
- `scripts/review-diff.sh` validates cross-file invariants on every pull request: monotonic `ARCHITECTURE.md` ADR numbering, `modules/*.nix` systemd unit coverage in `scripts/check.sh`, `SOUL.md`/`skills-core/` test parity, 4-plugin parity, test coverage for new Python scripts, and Tier-1 diff leak scanning (`D-26`).
- With `OPENROUTER_API_KEY` configured in CI, `--semantic` runs a decoupled, zero-tool read-only LLM reviewer against the 5-point checklist and diff, emitting deterministic JSON diagnostics (`--emit-remediation`) with a hard 1-retry auto-remediation cap and updating a single sticky PR comment on `CHANGES_REQUESTED` (`D-30`).
- `scripts/verify-pi-ui.py` provides WSL2/PC Playwright smoke tests for Pi web UIs, with an opt-in `--vision` flag for strict-JSON multimodal screenshot grading of blank renders, clipped text, and error banners (`D-38`).

### Layer 4 — Score (Quantitative Regression Detection)
- `hermes-trace-eval.service` runs daily on the Pi at zero token cost, reading live WAL-mode SQLite transcripts (`/var/lib/hermes/state.db`, `mode=ro` + `PRAGMA query_only = ON`) to emit atomic daily UTC JSON scorecards (`D-25`), compute `--trend-days` deltas (`D-37`), and fire `watchdog-alert@%n.service` on 7-day regressions (`D-40`).
- `scripts/bench-hermes-golden.py` replays 20 Tier-2-safe golden scenarios (`tests/golden_cases.json`) spanning core ADRs, 4 adversarial prompt-injection payloads (`D-35`), and multi-turn recovery loops (`D-37`), with offline `--dry-run --strict` verification in CI and committed model baselines in `tests/baselines/`.

## 4. Security Model & Data Classification

`pi-nixos` is designed to live in a public Git repository without weakening operational security. Every value falls into one of two tiers (see [SECURITY.md](SECURITY.md) for the full policy and vulnerability reporting process):

- **Tier 1 (Encrypted only in `secrets/pi.yaml` via `sops-nix` + `age`):** API keys, OAuth/bot tokens, passwords, private keys, specific Tailscale node IPs, private LAN IPs, MAC addresses, `*.ts.net` hostnames, device serials, and personal/family identifiers. Rendered only to `/run/secrets/` at boot or passed via systemd `LoadCredential` (`0400`/`0440`).
- **Tier 2 (Public-safe in Git):** Declarative Nix modules, package lists, systemd unit definitions, service ports, resource ceilings, RFC/loopback ranges (`127.0.0.1`, `100.64.0.0/10`, `::1`), generic username (`carlo`), and `sops.placeholder.*` / `config.sops.templates.*` references.

Three independent gates enforce this boundary: `net-id-guard` and `D-03` plaintext scans in `scripts/check.sh`, added-line Tier-1 diff scanning in `scripts/review-diff.sh`, and full-history `gitleaks` scanning in `.github/workflows/ci.yml`.

## 5. Selected Engineering War Stories (Ratcheted ADRs)

The real value of a declarative infrastructure repo is the scar tissue encoded in its invariants. Six representative failure modes permanently ratcheted in `ARCHITECTURE.md` and `scripts/check.sh`:

| ADR | Failure Mode | Root Cause | Permanent Fix & Mechanical Ratchet |
| :--- | :--- | :--- | :--- |
| **D-10** | Samba panicked on startup (`Could not bind to any sockets`) | Samba 4.25 skips `POINTOPOINT` non-broadcast TUN interfaces (`tailscale0`) when `bind interfaces only = yes` is set | Dropped `bind interfaces only = yes`; enforced tailnet-only access via `openFirewall = false` + `trustedInterfaces = [ "tailscale0" ]` + `hosts allow = 100.64.0.0/10` |
| **D-12** | Supermemory failed on NixOS (`Could not unlock local storage`) | `supermemory-server` derives its local store encryption key from `/etc/machine-id` | Per-service `BindReadOnlyPaths` mounts the legacy Debian `machine-id` exclusively into `supermemory.service`, unlocking the 13.1 MB store non-destructively |
| **D-13** | SSH PAM broke after reboot (`unix_chkpwd` execve failed) | Early-boot `rtl9210-usb-reset.service` (`Before=local-fs-pre.target`) lacked `DefaultDependencies=false`, causing systemd to break a `sysinit.target` cycle by deleting `suid-sgid-wrappers.service` | Added `unitConfig.DefaultDependencies = false;` and ratcheted it in `check.sh` |
| **D-16** | `/mnt/ssd` dropped mid-run (`usb 1-1.1` error `-71`/`-110`), crashing Supermemory with `SIGBUS` | Mainline NixOS lacked the no-autosuspend udev rules for VIA VL805 + RTL9210, and watchdog failures only logged to journald | Added udev autosuspend disable + `usb-storage.quirks=0bda:9210:u`, ordered Hermes after `supermemory.service`, and wired zero-token `OnFailure=watchdog-alert@%n.service` Telegram alerts |
| **D-17 / D-18** | PGlite snapshot ballooned from 18.6 MB to 5.3 GB in 3h44m; `>2.5 KB` notes stuck `failed` | Free OpenRouter model ignored strict `json_schema`, triggering 60s Rivet retry storms; `TimeoutStopSec=30` sent `SIGKILL` mid-flush | Moved to paid `openai/gpt-oss-20b`, raised `TimeoutStopSec = 60`, added `/v3/search` chunk fallback, and enforced `<= 2400`-byte auto-chunking + failed-doc detection |
| **D-20** | `skills-mutable-drive-sync` silently exited `0` with `0` files | Upstream `auth.py` (`secure_parent_dir`) unconditionally `chmod 0700`'d `/var/lib/hermes` regardless of `HERMES_MANAGED` / `HERMES_SKIP_CHMOD` | Added `hermes-home-perms.path`/`.service` to restore `0750 hermes:hermes` automatically, staged shared read-only assets in `/var/lib/hermes-shared`, and made `ai-mem-repo-sync-drive.py` fail loudly on `PermissionError` |

See [ARCHITECTURE.md](ARCHITECTURE.md) for the complete `D-01..D-40` ADR ledger.

## 6. Repository Map & Documentation

```text
pi-nixos/
├── flake.nix                  # Pins nixpkgs (nixos-26.11), sops-nix, hermes-agent + WSL2 devShell
├── .sops.yaml                 # age public keys (WSL2 operator + Pi ed25519 host key)
├── secrets/pi.yaml            # SOPS-encrypted Tier-1 secrets
├── docs/assets/               # Conceptual architecture diagrams referenced by README.md
├── hosts/pi/configuration.nix # Pi 4B base OS, extlinux, /mnt/ssd, zramSwap, Samba, Tailscale, sops-nix
├── modules/
│   ├── memory.nix             # Supermemory (:6767, nix-ld) + ai-mem/ ingest, publish & backup timers
│   ├── hermes.nix             # Hermes Managed Mode, SOUL.md (41 lines), 4 active plugins, skills-core/mutable
│   ├── watchdogs.nix          # api-spend-breaker ($7/$10), hermes-watchdog, state-snapshot, trace-eval
│   ├── comms.nix              # Sandboxed read-only WhatsApp, draft-only digest-board, jobsearch, PhotoPrism
│   └── wol.nix                # Read-only wake-pc --status & SOPS-managed WoL helper
├── skills-core/               # Immutable NixOS-managed core skills
├── scripts/
│   ├── check.sh               # Master pre-commit/pre-deploy invariant, SAST, pytest & nix eval gate
│   ├── review-diff.sh         # Layer 3 cross-file + opt-in --semantic PR diff reviewer
│   ├── eval-hermes-traces.py  # Layer 4 zero-token SQLite trace grader & --trend-days regression diffing
│   ├── bench-hermes-golden.py # Layer 4 20-case golden behavioral replay benchmark
│   └── verify-pi-ui.py        # WSL2/PC Playwright UI smoke check & opt-in --vision screenshot grader
├── tests/                     # Unit/eval suites, 20 golden cases & committed Tier-2-safe baselines
├── OPERATIONS.md              # WSL2 deploy, rollback, SOPS, benchmark & live inspection runbook
├── ARCHITECTURE.md            # Full topology & binding ADRs (D-01..D-40)
├── AGENTS.md                  # Machine-facing rules & blast-radius guardrails for coding agents
├── SECURITY.md                # Tier-1/Tier-2 classification & private vulnerability reporting
├── CONTRIBUTING.md            # PR workflow & contribution guidelines
└── LICENSE                    # MIT
```

### Where to Go Next
- **Deploy, rollback, edit SOPS secrets, or run benchmarks:** [OPERATIONS.md](OPERATIONS.md)
- **Full ADR ledger (`D-01..D-40`) & keep/cut scope:** [ARCHITECTURE.md](ARCHITECTURE.md)
- **Strict coding-agent rules & bounce-back protocol:** [AGENTS.md](AGENTS.md)
- **Security policy & reporting:** [SECURITY.md](SECURITY.md) | **Contributing:** [CONTRIBUTING.md](CONTRIBUTING.md) | **License:** [LICENSE](LICENSE) (MIT)

## 7. References & Design Lineage

- **Loop Engineering Framework:** Logan Hennessy & Smitha Kolan (Google Cloud Tech), [*How Google engineers build production AI agent loops*](https://x.com/GoogleCloudTech/status/2129999268446400616) (Dec 2026) — establishes the 4-layer `Learn -> Guard -> Review -> Score` harness model and core premise (*"A decent model with a great harness consistently beats a great model with a bad harness"*).
- **Agent Runtime & Hook Architecture:** [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) — managed runtime, `pre_llm_call` / `pre_tool_call` / `register_system_prompt_section` plugin hooks, and Telegram gateway/dashboard.
- **Declarative OS & Secret Custody:** [NixOS](https://nixos.org) (`nixos-26.11` flakes) and [Mic92/sops-nix](https://github.com/Mic92/sops-nix) (`age`-encrypted runtime templates and systemd `LoadCredential`).
- **Private Mesh & Deterministic Gates:** [Tailscale](https://tailscale.com) (WireGuard tailnet isolation), [Ruff](https://docs.astral.sh/ruff/) (`flake8-bandit` SAST), [Mypy](https://mypy-lang.org/), [Statix](https://github.com/oppiliappan/statix), [ShellCheck](https://www.shellcheck.net/), and [Gitleaks](https://github.com/gitleaks/gitleaks).
