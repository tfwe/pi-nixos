# ARCHITECTURE.md — `pi-nixos`

Living Constitution for the Raspberry Pi 4B NixOS agent server: design philosophy, topology, custody boundaries, active core invariants, and keep/cut scope. Full monotonic ADR history (`D-01`+) lives in [docs/DECISIONS.md](docs/DECISIONS.md).

## 1. Design Philosophy

One front-door personal assistant (Pi Hermes + Supermemory) serving two real goals while eliminating config drift and cognitive overwhelm:

1. **Career & portfolio engineering:** Detached repo-local `agy` coding lanes (`lane-run.sh`), verified portfolio repos, and `~/resume/facts.yaml` as single career source of truth.
2. **Personal notification filter & correspondence:** Daily action digest, structurally read-only WhatsApp summaries (`armReadOnlyGuard`), and draft-only Gmail threads (human reviews and sends).

Core principle: **immutable OS/core vs. reversible self-improvement.** NixOS owns OS config, systemd units, `config.yaml`, lean `SOUL.md` (`<= 100` lines), and read-only `skills-core/`. Agent-editable domain skills live exclusively in `/var/lib/hermes/skills-mutable/` as a Git repo with auto-commit, 1-line rationale, mechanical ref check, and a 30-day unused archive cap for clean `git revert` rollback.

## 2. Topology & Custody Boundaries

```text
Ubuntu WSL2 PC (pc, 16c / 23 GiB RAM, x86_64)
  ├── Control plane: Determinate Nix + qemu-user-binfmt + gh auth + sops/age operator key
  ├── Git remote: public GitHub repo (tfwe/pi-nixos)
  └── Remote deploy from pc (nixos-rebuild --target-host --sudo over Tailscale)
        │
        ▼
Raspberry Pi 4B Rev 1.5 (pi, aarch64, 3.7 GiB RAM)
  ├── OS disk: 58 GB SD card (NixOS 26.11, ext4 NIXOS_SD, zramSwap 1.8G zstd)
  ├── Secrets: sops-nix decrypts secrets/pi.yaml via /etc/ssh/ssh_host_ed25519_key -> /run/secrets/
  ├── Data disk: 256 GB Toshiba NVMe SSD in RTL9210 USB enclosure (/mnt/ssd, nofail)
  │     └── 166 GB live PhotoPrism + Supermemory data
  ├── Memory hub: Supermemory (:6767, container drive-ai-memory) <-> Google Drive AI-Memory/
  └── Agent & services: hermes-gateway (Telegram), hermes-dashboard (tailnet :9119, basic auth), digest-board (tailnet :9130), jobsearch-serve (tailnet :8770), govee-lights (tailnet :8900), photoprism (:2342, 0770), samba-smbd (tailscale0 allowlist), watchdogs
```

### Hard Security Boundaries vs. Soft Operational Guardrails

- **Hard security boundaries (enforced by kernel, crypto, SSH, or firewall):** `sops-nix` + `age` secret custody (`D-03`), systemd mount-namespace sandboxing (`D-24`, `D-34`), dedicated unprivileged service accounts (`hermes`, `aimem`, `comms`, `jobsearch`, `photoprism`, `govee`, `D-42`, `D-43`, `D-56`), the WSL2 `hermes-runner` `ForceCommand` allowlist (`D-41`), explicit `tailscale0` TCP port allowlisting with `--netfilter-mode=nodivert` and tailnet-IP SOPS binds (`D-43`), and structural read-only WhatsApp / draft-only Gmail env locks (`D-06`).
- **Soft, availability-biased operational guardrails (not security boundaries):** Fail-open runtime plugin hooks (`api-spend-breaker` mode checks in `context-breaker` and `dispatch-envelope-gate`, write-size/truncation gates in `D-23`/`D-39`) and tool `approvals.deny` globs. These reduce accidental cost and operational churn without wedging sessions on hook errors; **provider-side billing caps** (OpenRouter key/account credit limits) remain the true hard spending limit.
- **Public Funnel ingress boundary (D-88):** `supermemory-mcp-http` is the sole service intended for public internet reachability via out-of-band Tailscale Funnel TLS termination (`443` -> `127.0.0.1:6768`). Because Funnel is configured outside NixOS, Nix/tests enforce that the unit binds only `127.0.0.1:6768`, ports `80`/`443`/`6768` stay closed on firewall allowlists, and all `/mcp` traffic requires OAuth 2.1 PKCE `S256` Bearer tokens plus `client_id`/`client_secret` and rate/backoff limits.
- **Public Funnel SWE subpath boundary (D-89 / D-91 / D-92):** `wsl-swe-mcp-http` (`127.0.0.1:6769`, Funnel `:443` subpath `/swe/mcp`, prefix-stripped) extends Funnel MCP ingress using `wsl_swe_mcp_oauth_client_id`/`_secret` in `secrets/pi.yaml`, emits RFC 9728 `WWW-Authenticate` `resource_metadata` pointing to `/.well-known/oauth-protected-resource/swe/mcp`, and relies on `supermemory-mcp-http` (`SUPERMEMORY_MCP_EXTRA_SUBPATH_DISCOVERY=/swe:mcp:swe`) to serve that root `/.well-known/` fallback metadata when enabled. It enforces OAuth 2.1 PKCE `S256` (`mcp:swe`), runs as `hermes` with zero `ReadWritePaths`, keeps `6769` closed on LAN/`tailscale0`, and dispatches strictly through the D-41 `wsl-run` -> `hermes-wsl-dispatch` boundary.

## 3. Active Constitutional Invariants

Core architectural, custody, and runtime invariants enforced on every PR. See [docs/DECISIONS.md](docs/DECISIONS.md) for the complete append-only ADR ledger (`D-01`+) and [docs/app-flake-contract.md](docs/app-flake-contract.md) for standalone Pi app-flake requirements.

| Ref | Constitutional Invariant | Enforcement |
| :--- | :--- | :--- |
| D-01 | Build `aarch64-linux` on WSL2 `x86_64`; deploy via `nixos-rebuild switch --target-host --sudo` with `trusted-users = [ "root" "@wheel" ]`. | `scripts/nix-invariants.nix`, `./scripts/check.sh` |
| D-02 | Use cached mainline `nixpkgs` kernel + `generic-extlinux-compatible` (never `nixos-hardware` RPi4 module). | `scripts/nix-invariants.nix`, `./scripts/check.sh` |
| D-03 | Manage all Tier 1 secrets via `sops-nix` + `age` (`secrets/pi.yaml`) and `sops.templates`; zero plaintext keys or IPs. | `./scripts/check.sh`, `net-id-guard` |
| D-04 | Immutable NixOS core (`config.yaml`, `SOUL.md <= 100` lines, `skills-core/`) vs. Git-backed `/var/lib/hermes/skills-mutable/`. | `tests/test_harness_evals.py` |
| D-05 | `$7/mo` warn / `$10/mo` hard API spend circuit breaker; `agy` for coding lanes & correspondence; cheap Flash/free model for Pi parent (provider billing caps remain the outer hard billing limit). | `modules/watchdogs.nix`, `modules/hermes.nix`, `tests/test_spend_breaker.py` |
| D-06 | Structurally read-only WhatsApp (`armReadOnlyGuard`) and draft-only Gmail; zero autonomous outbound messaging. | `modules/comms.nix`, `tests/test_whatsapp_read_only_guard.py` |
| D-07 | Repo-specific skills and `check.sh` stay in each repo's `.agents/`, never stuffed into global Pi Hermes home. | Repo boundary discipline |
| D-09 | Keep Debian 13 SD untouched as physical rollback; never format or `autoFormat` `/mnt/ssd` (`166 GB` live data). | `./scripts/check.sh`, `tests/test_nix_eval_invariants.py` |
| D-41 | WSL2 control via unprivileged `hermes-runner` `ForceCommand` allowlist (`shell=False`, zero SOPS/`gh`/`sudo` access). | `tests/test_wsl_dispatch.py`, `setup-hermes-runner.sh` |
| D-42 | Isolate background services onto dedicated system users (`aimem`, `comms`, `jobsearch`) with `ProtectHome`/`ProtectSystem`. | `tests/test_service_user_isolation.py`, `nix-invariants.nix` |
| D-43 | Explicit `tailscale0` TCP port allowlist, `--netfilter-mode=nodivert`, tailnet-IP SOPS binds, and static `photoprism` `0770`. | `tests/test_network_hardening.py`, `nix-invariants.nix` |
| D-44 | Isolate secret-bearing `semantic-review` job in `.github/workflows/ci.yml` (runs `git show origin/${{ github.base_ref }}:scripts/review-diff.sh`), strip `pull-requests: write` from `ci`, and expand `PROTECTED_PATCH_PREFIXES`/`PROTECTED_PATCH_FILES` (`.github/`, `.githooks/`, `scripts/review-diff.sh`, `scripts/check.sh`, `flake.nix`, `flake.lock`). | `.github/workflows/ci.yml`, `tests/test_wsl_dispatch.py` |
| D-45 | Remove `comms`/`jobsearch`/`aimem` from group `hermes`; add `hermes-shared` + scoped POSIX ACLs, narrow `digest-board` `ReadWritePaths`, bind `photoprism` to `pi_tailscale_ip`, client-side `age`-encrypt `supermemory-backup` (`.tar.gz.age`), and document `wheelNeedsPassword = false` in `SECURITY.md`. | `tests/test_host_isolation_d45.py`, `scripts/nix-invariants.nix` |
| D-48 | Enforce structural & Nix invariants via batched `scripts/nix-invariants.nix` + `pytest` AST checks instead of grep sprawl. | `tests/test_structural_invariants.py`, `nix-invariants.nix` |
| D-51 | Fail-closed `+`-line redactor/truncation corruption gate (`redactor_gate.py`) in `apply-patch` and `review-diff.sh`. | `tests/test_redactor_gate.py`, `review-diff.sh` |
| D-54 / D-55 / D-71 | Standalone app-flake contract (`docs/app-flake-contract.md`), base-ref Gatekeeper (`review-diff.sh`), and `<= 15 KB` Constitution + `docs/DECISIONS.md` ledger split. | `tests/test_review_diff.py`, `tests/test_structural_invariants.py` |
| D-88 | Remote Supermemory MCP bridge (`supermemory-mcp-http`) binds strictly `127.0.0.1:6768` with OAuth 2.1 PKCE `S256`, rate/backoff limiting, SOPS `0400` credentials, `DynamicUser`, and `6768` closed on LAN/`tailscale0` for out-of-band Tailscale Funnel. | `scripts/nix-invariants.nix`, `tests/test_nix_eval_invariants.py`, `tests/test_supermemory_mcp_http.py` |
| D-89 / D-91 / D-92 | Remote WSL2 SWE MCP bridge (`wsl-swe-mcp-http`, enabled on `127.0.0.1:6769`, Funnel `:443` prefix-stripped `/swe/mcp`, RFC 9728 `WWW-Authenticate` -> `/.well-known/oauth-protected-resource/swe/mcp`) binds strictly loopback with OAuth 2.1 PKCE `S256` (`mcp:swe`), `User = "hermes"` zero `ReadWritePaths`, `6769` closed on LAN/`tailscale0`, reusing D-41 `wsl-run`. | `scripts/nix-invariants.nix`, `tests/test_nix_eval_invariants.py`, `tests/test_wsl_swe_mcp_http.py`, `tests/test_supermemory_mcp_http.py` |

## 4. Target Scope: Keep vs. Cut (Stages 1–3)

- **Active services (9):** `hermes-gateway`, `hermes-dashboard`, `supermemory`, `digest-board`, `jobsearch-serve`, `govee-lights`, `llm-arbiter`, `whatsapp-spike-listener`, `photoprism`.
- **Remote MCP ingress (1, D-88):** `supermemory-mcp-http` (`127.0.0.1:6768`, `DynamicUser`, OAuth 2.1 PKCE `S256`, read/write `supermemory_search`/`list`/`save`) — exposed via out-of-band Tailscale Funnel HTTPS `443` -> `127.0.0.1:6768`.
- **Remote SWE MCP ingress (1, D-89 / D-91 / D-92):** `wsl-swe-mcp-http` (`127.0.0.1:6769`, `User = "hermes"`, zero `ReadWritePaths`, OAuth 2.1 PKCE `S256` `mcp:swe`, 9 `swe_*` tools over `wsl-run`) — exposed via out-of-band Tailscale Funnel HTTPS `443` subpath `/swe/mcp` -> `127.0.0.1:6769` (prefix-stripped; `WWW-Authenticate` -> `/.well-known/oauth-protected-resource/swe/mcp`, root `/.well-known/` fallback served by `supermemory-mcp-http`).
- **Active timers (13):** `ai-mem-ingest`, `ai-mem-publish`, `supermemory-backup`, `resume-drive-sync`, `skills-mutable-drive-sync`, `pi-nixos-drive-sync`, `api-spend-breaker`, `hermes-watchdog`, `hermes-state-snapshot`, `hermes-trace-eval`, `govee-lights-off`, `govee-lights-astral`, `staged-coder-watcher`.
- **Keep plugins (4):** `dispatch-envelope-gate` (active routes + `agy-run`), `context-breaker`, `advanced-delegation`, `local-supermemory`.
- **Context ceilings:** `SOUL.md <= 100` lines (~5.3 KB), `file_read_max_chars <= 16000`, `tool_output.max_bytes <= 6000` (`max_lines <= 400`), `compression.threshold_tokens <= 18000` (`threshold: 0.30`), and `context-breaker` 36K cap on 65K local routes (D-78).
- **Cut permanently (do not reintroduce):** `writer-route-gate`, `claim-gate-hook`, `sync.sh` manual whitelist, `hermes-unit-guard`, `hermes-prompt-sync.py`, `hermes-watchdog-bind.py`, retired `gemini-app` shims, Writer weekly report cron, `delegation-live-stages.patch`.
