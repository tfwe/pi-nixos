# pi-nixos

**A declarative NixOS control plane and 4-layer bounded-autonomy agent harness for a Raspberry Pi 4B, built remotely on `x86_64` and deployed over Tailscale.**

## 60-Second Overview

`pi-nixos` runs an always-on personal AI assistant ([NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent)), a local long-term memory hub (self-hosted Supermemory synced with Google Drive), and a handful of sandboxed personal services (PhotoPrism, Samba, read-only WhatsApp summaries, draft-only Gmail digests) on a 3.7 GiB RAM Raspberry Pi 4B.

Rather than maintaining a fragile pet server by hand, the entire OS, every service unit, and the agent's core prompt and skills are declared in NixOS, built remotely on an `x86_64` WSL2 workstation, and deployed atomically over Tailscale. Agent self-improvement is confined to a single Git-backed folder so any bad edit rolls back with `git revert`, and every production failure mode encountered during bring-up is permanently locked out by an Architecture Decision Record (`D-01`+ in [docs/DECISIONS.md](docs/DECISIONS.md)) paired with automated checks in `tests/` and `scripts/check.sh`.

> **Scope & Non-Goals:** `tfwe/pi-nixos` is a **single-node personal production homelab and AI-harness reference architecture**, intentionally pinned to specific hardware (Raspberry Pi 4B Rev 1.5, a 256 GB NVMe SSD in a Sabrent RTL9210 USB enclosure, and an `x86_64` WSL2 build host). It is **not** a turnkey, multi-user, or multi-hardware NixOS template—publish it to study the hardening patterns, ADRs, and verification ratchets, not as a drop-in starter kit.

### Top 5 ADRs to Read First

1. **[D-02](docs/DECISIONS.md) — Cached mainline kernel & remote WSL2 builds:** Why `nixos-hardware` is intentionally omitted so the Pi boots headless from 100% `cache.nixos.org` binaries without multi-hour QEMU compiles.
2. **[D-04](docs/DECISIONS.md) — Immutable OS core vs. Git-backed mutable skills:** How NixOS locks down `config.yaml`, `SOUL.md` (`<= 100` lines), and `skills-core/` while isolating agent-authored skills in a revertible Git repo.
3. **[D-41](docs/DECISIONS.md) — Unprivileged WSL2 `hermes-runner` ForceCommand boundary:** How `wsl-run` replaces interactive SSH as `carlo` with a root-owned Python allowlist (`shell=False`) and zero access to SOPS keys, `gh` auth, or `sudo`.
4. **[D-42](docs/DECISIONS.md) — Dedicated service-user isolation off `carlo`:** How background daemons and timers are split onto `aimem`, `comms`, and `jobsearch` with `ProtectHome=true` so no daemon shares the admin UID.
5. **[D-43](docs/DECISIONS.md) — Explicit `tailscale0` TCP allowlist & `--netfilter-mode=nodivert`:** How per-port tailnet firewalling, tailnet-IP SOPS binds, and static `photoprism` `0770` storage replace blanket `trustedInterfaces` and `0.0.0.0` binds.

## 1. The Engineering Problem

Running a persistent AI agent on edge hardware exposes failure modes that rarely surface in short-lived chat sessions:

- **Prompt and skill entropy:** Production telemetry from the legacy Debian host revealed ~1:1 skill auto-patch churn (174 edits across 211 uses) and a 24 KB `SOUL.md` system prompt burning token budget on every turn (`D-04`).
- **Runaway token and API spend:** Marathon threads (100–575 messages, up to 10.3M tokens/session, 835 compactions in 14 days), unbounded tool outputs (`file_read_max_chars: 100000`), and paid delegation defaults drove ~$3.20–$3.42/day in unbudgeted API spend, while a 513k-token compaction failure showed that stalled compression loops can keep re-billing (`D-05`, `D-39`).
- **Silent host drift and storage fragility:** Hand-maintained systemd units, upstream permission resets (`0700` breaking cross-service sync silently), and USB-NVMe autosuspend wedges caused cascading failures without operator alerts (`D-16`, `D-20`, `D-22`).
- **Over-privileged agent execution:** Giving an LLM agent shell access on the same host as personal photos, local memory stores, and messaging accounts creates an unacceptable blast radius without kernel-level filesystem isolation, dedicated service UIDs, and strict cross-host boundaries (`D-06`, `D-24`, `D-34`, `D-41`, `D-42`).

### Core Architectural Thesis

1. **Immutable OS core vs. reversible self-improvement:** NixOS owns the kernel, packages, systemd units, `config.yaml`, lean `SOUL.md` (`<= 100` lines; currently 42 lines), and read-only `skills-core/`. Agent-authored domain skills live exclusively in a Git-backed `/var/lib/hermes/skills-mutable/` repository with mechanical linting, auto-commits, and a 30-day `.archive/` retention cap so any regression rolls back via `git revert` (`D-04`, `D-22`, `D-31`).
2. **Ratchet-driven reliability:** Every production failure mode discovered during bring-up and burn-in is closed with two artifacts in the same commit: a mechanical test/assertion ratchet (`tests/` / `scripts/check.sh`) and, for architectural/security/custody changes, one concise binding ADR row in `docs/DECISIONS.md` (`D-01`+) (evaluated via `nix eval --json --apply` and static/unit checks).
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
        RUNNER["hermes-runner (D-41)<br/>ForceCommand allowlist, no carlo/SOPS/gh"]
        REPO --> GATE --> NIX
        SOPS_OP -.-> REPO
    end

    subgraph PI["Raspberry Pi 4B Target (aarch64, 3.7 GiB RAM)"]
        OS["NixOS 26.11 (58 GB SD Card)<br/>extlinux + zramSwap 1.8G zstd<br/>tailscale0 allowlist + nodivert (D-43)"]
        SECRETS["sops-nix Runtime Decrypt<br/>/etc/ssh/ssh_host_ed25519_key -> /run/secrets/"]
        SSD["256 GB NVMe SSD (/mnt/ssd, nofail)<br/>RTL9210 USB quirk + no-autosuspend udev"]

        subgraph HERMES["Hermes Managed Mode (user: hermes, ProtectSystem=strict, ProtectHome=true)"]
            GW["hermes-gateway (Telegram) + hermes-dashboard (tailnet :9119)"]
            PLUGINS["4 Active Plugins (soft fail-open guardrails)<br/>context-breaker, dispatch-envelope-gate,<br/>advanced-delegation, local-supermemory"]
            SKILLS["Immutable skills-core/ +<br/>Git-backed skills-mutable/"]
            GW --- PLUGINS --- SKILLS
        end

        subgraph MEM["Local Memory Hub (user: aimem, ProtectHome=true)"]
            SM["Supermemory (:6767, nix-ld)<br/>BindReadOnlyPaths legacy machine-id"]
            DRIVE["ai-mem-ingest / publish / backup<br/>Google Drive AI-Memory/ projection"]
            SM <--> DRIVE
        end

        subgraph COMMS["Isolated Services (users: comms, jobsearch, photoprism)"]
            WA["whatsapp-spike-listener (read-only)"]
            DB["digest-board (Gmail draft-only)"]
            JS["jobsearch-serve (tailnet :8770)"]
            PP["photoprism (:2342, 0770) + samba-smbd (tailnet :445)"]
        end

        subgraph WATCH["Watchdogs & Telemetry"]
            SB["api-spend-breaker ($7 warn / $10 soft breaker)"]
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
    HERMES -. "wsl-run (SSH ForceCommand, D-41)" .-> RUNNER
```

</details>

### Hardware & Storage Design Choices

- **Cached mainline kernel over `nixos-hardware`:** Importing `nixos-hardware.nixosModules.raspberry-pi-4` pins a downstream `linux-rpi` kernel that misses `cache.nixos.org` and triggers multi-hour QEMU builds. Using the mainline `nixpkgs` kernel with `boot.loader.generic-extlinux-compatible` boots headless cleanly from 100% prebuilt binary cache (`D-02`).
- **Non-destructive SSD adoption:** The 256 GB NVMe SSD carries 166 GB of live PhotoPrism and Supermemory data. It mounts with `nofail` (never `autoFormat`), disables USB autosuspend on both the VIA VL805 controller and RTL9210 bridge via udev rules, and applies `usb-storage.quirks=0bda:9210:u` (`D-09`, `D-16`).
- **Zero-migration binary compatibility:** Self-hosted `supermemory-server` runs unmodified off `/mnt/ssd` via `programs.nix-ld.enable = true` (`D-11`), while a per-service `BindReadOnlyPaths` mount supplies the legacy `/etc/machine-id` required to unlock its encrypted local store without altering the NixOS host identity (`D-12`).
- **Tailnet-only ingress with explicit port allowlist:** Blanket `trustedInterfaces = [ "tailscale0" ]` is removed in favor of `networking.firewall.interfaces.tailscale0.allowedTCPPorts = [ 445 2342 8770 8900 9119 9130 ]` paired with `services.tailscale.extraSetFlags = [ "--netfilter-mode=nodivert" ]`. Samba keeps `openFirewall = false` and `hosts allow = 100.64.0.0/10` (`D-10`), while `hermes-dashboard` (`:9119`, basic auth) and `jobsearch-serve` (`:8770`) bind directly to `sops.placeholder.pi_tailscale_ip` (`D-43`).

## 3. The 4-Layer Agent Harness

Autonomous self-improvement is bounded by a closed four-layer loop-engineering harness (**Learn → Guard → Review → Score**), adapted from Google Cloud Tech's [*How Google engineers build production AI agent loops*](https://x.com/GoogleCloudTech/status/2129999268446400616) and extended for an edge NixOS host with kernel-level systemd mount-namespace sandboxing, dedicated service UIDs, soft API spend circuit breakers, and ADR-to-`check.sh` ratchets.

![Bounded-Autonomy 4-Layer Control Loop: Learn, Guard, Review, Score](docs/assets/bounded-autonomy-loop.jpg)

| Layer | Responsibility | Key Mechanisms | Primary ADRs |
| :--- | :--- | :--- | :--- |
| **1. Learn** | Reversible skill evolution & session continuity | Lean `SOUL.md` (`<= 100` lines), immutable `skills-core/`, Git-backed `skills-mutable/` with path-triggered + 6h `hermes-state-snapshot` linting & 30d `.archive/` cap, session-start `active-task-checkpoints` injection | `D-04`, `D-22`, `D-28`, `D-31` |
| **2. Guard** | Hard OS/network boundaries + soft operational guardrails & SAST | **Hard:** `ProtectSystem=strict` + `ProtectHome=true` (`hermes`, `aimem`, `comms`, `jobsearch`), `wsl-run` ForceCommand (`hermes-runner`), explicit `tailscale0` allowlist + `nodivert`, read-only WhatsApp / draft-only Gmail, `ruff` (`S` SAST) / `mypy` / `shellcheck` / `statix`. **Soft (fail-open):** `$7/$10` `api-spend-breaker` + `free-only-openrouter` hooks, `llm-arbiter` truncation/write-size gate, `approvals.deny` globs | `D-05`, `D-06`, `D-23`, `D-24`, `D-29`, `D-33`, `D-34`, `D-36`, `D-39`, `D-41`, `D-42`, `D-43` |
| **3. Review** | Decoupled cross-file, semantic & visual verification | `scripts/review-diff.sh` static PR invariant gate + opt-in read-only `--semantic` reviewer (JSON bounce-back, 1-retry cap, sticky CI comment), opt-in `--vision` Playwright UI grading (`scripts/verify-pi-ui.py`) | `D-26`, `D-30`, `D-38` |
| **4. Score** | Offline trace grading & behavioral replay | Daily zero-token `hermes-trace-eval` over WAL-mode `state.db` + `--trend-days` 7-day regression alerts, 20-case Tier-2-safe `bench-hermes-golden.py` suite (prompt-injection + multi-turn recovery) with committed baselines | `D-25`, `D-27`, `D-35`, `D-37`, `D-40` |

### Layer 1 — Learn (Bounded Self-Improvement)
- `hermes-state-snapshot.service` runs as `hermes:hermes` on both a rate-limited `systemd.path` watcher (`TriggerLimitBurst=3` / `30s`) and a 6-hour timer, serialized via `fcntl.flock` (`D-22`, `D-31`). Every mutable skill edit is mechanically linted before auto-commit, and skills untouched for 30 days (measured by `max(mtime, last_git_commit_ts)` to avoid `ext4 relatime` false refreshes) are moved into `.archive/` in a separate revertible commit.
- Active task checkpoints under `/var/lib/hermes/state/tasks/*.md` (14-day tmpfiles retention) are surfaced once at session start via `register_system_prompt_section` (`max_chars=1000`, `max_files=6`), preserving prompt-cache prefixes across subsequent turns (`D-28`).

### Layer 2 — Guard (Hard Boundaries vs. Soft Operational Guardrails)
- **Hard security boundaries (OS, kernel, network, and SSH enforced):**
  - **Kernel filesystem & UID isolation:** `hermes-gateway` and `hermes-dashboard` run as `hermes` under `ProtectSystem = "strict"`, `ProtectHome = true`, and `PrivateTmp = true` (`D-24`). All non-admin background services in `modules/memory.nix` and `modules/comms.nix` run under dedicated unprivileged accounts (`aimem`, `comms`, `jobsearch`) with `ProtectHome = true` and `commsSandboxBase`, leaving `hermes-shared-sync` as the sole documented `carlo` read-only bridge (`D-34`, `D-42`). PhotoPrism runs as a static `photoprism` user with `0770` storage (`D-43`).
  - **Cross-host & network containment:** Remote WSL2 actions from Hermes go through `wsl-run` targeting an unprivileged `hermes-runner` account restricted by SSH `ForceCommand` (`scripts/wsl/hermes-wsl-dispatch.py`, `shell=False`) with zero access to `carlo`'s SOPS keys, `gh` auth, or `sudo` (`D-41`). Tailscale ingress is restricted to explicit TCP ports `[445, 2342, 8770, 8900, 9119, 9130]` via `--netfilter-mode=nodivert` (`D-43`, `D-56`).
  - **Structural human-in-the-loop comms:** WhatsApp ingestion is locked to `WHATSAPP_READ_ONLY=1` / `ARM_READ_ONLY_GUARD=1` and Gmail correspondence runs strictly in `GMAIL_MODE=draft-only` (`D-06`).
- **Soft, availability-biased operational guardrails (not hard security boundaries):**
  - **Fail-open spend, dispatch, and truncation hooks:** `api-spend-breaker.service` queries OpenRouter's `/api/v1/key` monthly spend via `LoadCredential`, sends rate-limited zero-token Telegram warnings at `$7/mo`, and toggles `free-only-openrouter` mode at `$10/mo` for `context-breaker` (`pre_llm_call`) and `dispatch-envelope-gate` (`pre_tool_call`) (`D-23`). Similarly, `modules/hermes.nix` enforces `max_tokens: 6144` (`D-63`) while `context-breaker` enforces the `48K` local / `200K` cloud prompt cap (`D-68`) and bounces single-shot writes exceeding 150 lines or 6 KiB (`D-39`). Because these hooks are intentionally **fail-open** (so a broken hook or dry-run marker never wedges an active session), they are **soft operational guardrails**—**provider-side billing caps** (OpenRouter key/account credit limits) are the true hard spending limit.
  - **Command `approvals.deny` globs & prompt rules:** Pattern denylists and `SOUL.md` rules reduce accidental mistakes and token waste, but are never treated as a security boundary against prompt injection; containment relies on the hard kernel/UID/SSH/firewall boundaries above.
- **Static analysis & SAST:** Every PR runs `ruff` (including `flake8-bandit` `S` security rules), `mypy`, `shellcheck`, `statix`, `py_compile`, and single-call `nix eval --json --apply` NixOS invariant assertions (`D-21`, `D-29`, `D-33`, `D-36`).

### Layer 3 — Review (Author-Independent Verification)
- `scripts/review-diff.sh` validates cross-file invariants on every pull request: monotonic `docs/DECISIONS.md` ADR numbering, `modules/*.nix` systemd unit coverage across `scripts/nix-invariants.nix`, `tests/test_nix_eval_invariants.py`, and `scripts/check.sh`, `SOUL.md`/`skills-core/` test parity, 4-plugin parity, test coverage for new Python scripts, and Tier-1 diff leak scanning (`D-26`, `D-48`).
- With `OPENROUTER_API_KEY` configured in CI, `--semantic` runs a decoupled, zero-tool read-only Constitution Gatekeeper against the base-branch `ARCHITECTURE.md` Living Constitution and `docs/DECISIONS.md` ADRs, 5-point checklist, and diff, returning `PASS` (exit `0`), `VIOLATION [D-XX]` (exit `1`, emitting `--emit-remediation` JSON with a hard 1-retry cap), or `NEEDS-HUMAN` (exit `2`, protected-path escalation with no auto-retry) and updating or clearing a single sticky PR comment across verdicts (`D-30`, `D-55`).
- `scripts/verify-pi-ui.py` provides WSL2/PC Playwright smoke tests for Pi web UIs, with an opt-in `--vision` flag for strict-JSON multimodal screenshot grading of blank renders, clipped text, and error banners (`D-38`).

### Layer 4 — Score (Quantitative Regression Detection)
- `hermes-trace-eval.service` runs daily on the Pi at zero token cost, reading live WAL-mode SQLite transcripts (`/var/lib/hermes/state.db`, `mode=ro` + `PRAGMA query_only = ON`) to emit atomic daily UTC JSON scorecards (`D-25`), compute `--trend-days` deltas (`D-37`), and fire `watchdog-alert@%n.service` on 7-day regressions (`D-40`).
- `scripts/bench-hermes-golden.py` replays 20 Tier-2-safe golden scenarios (`tests/golden_cases.json`) spanning core ADRs, 4 adversarial prompt-injection payloads (`D-35`), and multi-turn recovery loops (`D-37`), with offline `--dry-run --strict` verification in CI and committed model baselines in `tests/baselines/`.

## 4. Security Model & Data Classification

`pi-nixos` is designed to live in a public Git repository without weakening operational security. Every value falls into one of two tiers (see [SECURITY.md](SECURITY.md) for the full hard-vs-soft enforcement boundary breakdown and vulnerability reporting process):

- **Tier 1 (Encrypted only in `secrets/pi.yaml` via `sops-nix` + `age`):** API keys, OAuth/bot tokens, passwords, private keys, specific Tailscale node IPs, private LAN IPs, MAC addresses, `*.ts.net` hostnames, device serials, and personal/family identifiers. Rendered only to `/run/secrets/` at boot or passed via systemd `LoadCredential` (`0400`/`0440`).
- **Tier 2 (Public-safe in Git):** Declarative Nix modules, package lists, systemd unit definitions, service ports, resource ceilings, RFC/loopback ranges (`127.0.0.1`, `100.64.0.0/10`, `::1`), generic username (`carlo`), and `sops.placeholder.*` / `config.sops.templates.*` references.

Three independent gates enforce this boundary: `net-id-guard` and `D-03` plaintext scans in `scripts/check.sh`, added-line Tier-1 diff scanning in `scripts/review-diff.sh`, and full-history `gitleaks` scanning in `.github/workflows/ci.yml`.

## 5. Top 3 Hardware & Linux War Stories (Ratcheted ADRs)

The real value of a declarative infrastructure repo is the scar tissue encoded in its invariants. Three concrete Pi 4B / NixOS failure modes permanently ratcheted in `docs/DECISIONS.md` and `scripts/check.sh` / `tests/`:

| ADR | Failure Mode | Root Cause | Permanent Fix & Mechanical Ratchet |
| :--- | :--- | :--- | :--- |
| **D-13** | **SSH PAM broke after reboot** (`unix_chkpwd` `execve` failed) | Early-boot `rtl9210-usb-reset.service` (`Before=local-fs-pre.target`) lacked `DefaultDependencies=false`, causing systemd to break a `sysinit.target` ordering cycle by deleting `suid-sgid-wrappers.service` | Set `unitConfig.DefaultDependencies = false;` on `rtl9210-usb-reset.service` and ratcheted it via `scripts/nix-invariants.nix` + `tests/test_nix_eval_invariants.py` (run by `scripts/check.sh`) |
| **D-10** | **Samba panicked on startup** (`Could not bind to any sockets`) | Samba 4.25 skips `POINTOPOINT` non-broadcast TUN interfaces (`tailscale0`) during interface enumeration when `bind interfaces only = yes` is set | Dropped `bind interfaces only = yes`; enforced tailnet-only access via `openFirewall = false`, `hosts allow = 100.64.0.0/10`, and explicit `tailscale0` TCP allowlist + `--netfilter-mode=nodivert` (`D-43`) |
| **D-12** | **Supermemory refused to unlock on NixOS** (`Could not unlock local storage`) | `supermemory-server` derives its local store encryption key from `/etc/machine-id`, so NixOS's fresh host ID locked out the existing 13.1 MB SSD store | Mounted the SOPS-managed legacy Debian `machine-id` read-only into `supermemory.service` via `BindReadOnlyPaths`, unlocking the store non-destructively without altering host `/etc/machine-id` |

Additional burn-in incidents (USB-NVMe autosuspend wedges in `D-16`, PGlite retry-storm bloat in `D-17`/`D-18`, and upstream `0700` permission resets in `D-20`) are documented in the complete `D-01`+ ledger in [docs/DECISIONS.md](docs/DECISIONS.md).

## 6. Repository Map & Documentation

```text
pi-nixos/
├── flake.nix                  # Pins nixpkgs (nixos-26.11), sops-nix, hermes-agent, app flakes + WSL2 devShell
├── .sops.yaml                 # age public keys (WSL2 operator + Pi ed25519 host key)
├── secrets/pi.yaml            # SOPS-encrypted Tier-1 secrets
├── docs/
│   ├── DECISIONS.md           # Append-only monotonic ADR ledger (D-01+)
│   └── assets/                # Conceptual architecture diagrams referenced by README.md
├── hosts/pi/configuration.nix # Pi 4B base OS, extlinux, /mnt/ssd, zramSwap, Samba, Tailscale, sops-nix
├── modules/
│   ├── memory.nix             # Supermemory (:6767, nix-ld, user: aimem) + ai-mem/ ingest, publish & backup
│   ├── hermes.nix             # Hermes Managed Mode, SOUL.md (42 lines), 4 active plugins, skills-core/mutable
│   ├── watchdogs.nix          # api-spend-breaker ($7/$10 soft breaker), hermes-watchdog, snapshot, trace-eval
│   ├── comms.nix              # Isolated WhatsApp (read-only), digest-board (draft-only), jobsearch, PhotoPrism
│   ├── govee-lights.nix       # Govee H6008 app-flake wiring (:8900, Bluetooth, user: govee, D-56)
│   └── wol.nix                # Read-only wake-pc --status & SOPS-managed WoL helper
├── skills-core/               # Immutable NixOS-managed core skills
├── scripts/
│   ├── check.sh               # Master pre-commit/pre-deploy invariant, SAST, pytest & nix eval gate
│   ├── review-diff.sh         # Layer 3 cross-file + opt-in --semantic PR diff reviewer
│   ├── eval-hermes-traces.py  # Layer 4 zero-token SQLite trace grader & --trend-days regression diffing
│   ├── bench-hermes-golden.py # Layer 4 20-case golden behavioral replay benchmark
│   ├── verify-pi-ui.py        # WSL2/PC Playwright UI smoke check & opt-in --vision screenshot grader
│   └── wsl/                   # Root-owned hermes-runner ForceCommand dispatcher & setup script (D-41)
├── tests/                     # Unit/eval/hardening suites, 20 golden cases & Tier-2-safe baselines
├── OPERATIONS.md              # WSL2 deploy, rollback, SOPS, benchmark & live inspection runbook
├── ARCHITECTURE.md            # Living Constitution: topology, custody boundaries & keep/cut scope
├── AGENTS.md                  # Machine-facing rules & blast-radius guardrails for coding agents
├── SECURITY.md                # Tier-1/Tier-2 classification, hard vs. soft boundaries & reporting
├── CONTRIBUTING.md            # Solo & AI-agent PR-gated workflow
└── LICENSE                    # MIT
```

### Where to Go Next
- **Deploy, rollback, edit SOPS secrets, or run benchmarks:** [OPERATIONS.md](OPERATIONS.md)
- **Living Constitution, topology & keep/cut scope:** [ARCHITECTURE.md](ARCHITECTURE.md)
- **Full append-only ADR ledger (`D-01`+):** [docs/DECISIONS.md](docs/DECISIONS.md)
- **Strict coding-agent rules & bounce-back protocol:** [AGENTS.md](AGENTS.md)
- **Security policy & reporting:** [SECURITY.md](SECURITY.md) | **Workflow:** [CONTRIBUTING.md](CONTRIBUTING.md) | **License:** [LICENSE](LICENSE) (MIT)

## 7. References & Design Lineage

- **Loop Engineering Framework:** Logan Hennessy & Smitha Kolan (Google Cloud Tech), [*How Google engineers build production AI agent loops*](https://x.com/GoogleCloudTech/status/2129999268446400616) (Dec 2026) — establishes the 4-layer `Learn -> Guard -> Review -> Score` harness model and core premise (*"A decent model with a great harness consistently beats a great model with a bad harness"*).
- **Agent Runtime & Hook Architecture:** [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) — managed runtime, `pre_llm_call` / `pre_tool_call` / `register_system_prompt_section` plugin hooks, and Telegram gateway/dashboard.
- **Declarative OS & Secret Custody:** [NixOS](https://nixos.org) (`nixos-26.11` flakes) and [Mic92/sops-nix](https://github.com/Mic92/sops-nix) (`age`-encrypted runtime templates and systemd `LoadCredential`).
- **Private Mesh & Deterministic Gates:** [Tailscale](https://tailscale.com) (WireGuard tailnet isolation), [Ruff](https://docs.astral.sh/ruff/) (`flake8-bandit` SAST), [Mypy](https://mypy-lang.org/), [Statix](https://github.com/oppiliappan/statix), [ShellCheck](https://www.shellcheck.net/), and [Gitleaks](https://github.com/gitleaks/gitleaks).
