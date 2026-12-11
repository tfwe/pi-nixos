# AGENTS.md — `~/pi-nixos`

**Code-precedence rule:** If any prose document conflicts with working Nix files or `./scripts/check.sh`, trust the code and passing checks, then update the stale doc.

## Task -> File Routing Table

| If you need to... | Read / Run |
| :--- | :--- |
| Understand system topology, design philosophy, and active constitutional invariants | `ARCHITECTURE.md` |
| Understand *why* a choice was made, rejected alternatives, or append a new ADR | `docs/DECISIONS.md` |
| Deploy, rollback, or edit encrypted secrets | `OPERATIONS.md` |
| Verify any change before commit or deploy | `./scripts/check.sh` |
| Run automated PR diff review, prompt generator, or semantic reviewer | `./scripts/review-diff.sh` (`--print-review-prompt` / `--semantic` / `--format json` / `--emit-remediation`) |
| Edit Pi 4 OS, networking, swap, or mounts | `hosts/pi/configuration.nix` |
| Edit flake inputs, outputs, or WSL2 devShell | `flake.nix` |
| Run offline trace grader or Layer 4 behavioral evals | `scripts/eval-hermes-traces.py`, `tests/` |
| Run golden behavioral replay benchmark for model swaps / `SOUL.md` edits | `scripts/bench-hermes-golden.py`, `tests/golden_cases.json` |
| Run WSL2/PC headless-browser smoke & screenshot checks for Pi web UIs (opt-in `--vision` multimodal grading) | `scripts/verify-pi-ui.py`, `tests/test_verify_pi_ui.py` |
| Create or migrate a standalone Pi app flake | `docs/app-flake-contract.md` |

## Hard Blast-Radius Rules

1. **Never build Nix closures natively on the Pi 4** (3.7 GiB RAM). Build/evaluate on Ubuntu WSL2 (`x86_64`) and deploy remotely.
2. **Never re-add `nixos-hardware.nixosModules.raspberry-pi-4`** or uncached kernels/packages that trigger `aarch64` QEMU compilation on WSL2. Keep the cached mainline `nixpkgs` kernel + `boot.loader.generic-extlinux-compatible.enable = true`.
3. **Never remove `nix.settings.trusted-users = [ "root" "@wheel" ];`** in `hosts/pi/configuration.nix` (remote unsigned closure copies fail without it).
4. **Always `git add` new files before `nix eval` / `nixos-rebuild`** (flakes silently ignore untracked files).
5. **Secrets via `sops-nix` only (`secrets/pi.yaml`).** Never commit plaintext API keys, Tailscale auth keys, `.env` files, or private keys.
6. **Never touch, format, or enable `autoFormat` on `/mnt/ssd`** (256 GB NVMe SSD with 166 GB live PhotoPrism + Supermemory data). Only non-destructive `nofail` mounts are allowed.
7. **Never touch the legacy Debian 13 SD card** (physical rollback until Stage 3 runs 48h green).
8. **Credential & Git hygiene:** Keep `pi-nixos` and `gh` auth on WSL2 (not on the Pi). Use repo identity `tfw_e <93735375+tfwe@users.noreply.github.com>`. Never bypass hooks with `--no-verify`.
9. **Never run `nixos-rebuild switch` without explicit human approval**—run `./scripts/check.sh` first.

## Exact Commands (Run on Ubuntu WSL2)

```bash
# Required pre-commit & pre-deploy gate
./scripts/check.sh

# Pre-PR cross-file diff review + decoupled fresh-context prompt / semantic reviewer
./scripts/review-diff.sh --base origin/main
./scripts/review-diff.sh --base origin/main --print-review-prompt
./scripts/review-diff.sh --base origin/main --semantic
# Structured bounce-back diagnostics for coding-agent self-correction (1-retry cap, Issue #100)
./scripts/review-diff.sh --base origin/main --semantic --format json --emit-remediation /tmp/remediation.json

# Golden behavioral replay benchmark (offline dry-run + live model swap delta)
python3 scripts/bench-hermes-golden.py --dry-run --strict
# Committed Tier-2-safe baselines live in tests/baselines/ (live runs record base_url; keep it loopback)
python3 scripts/bench-hermes-golden.py --base-url http://127.0.0.1:8081/v1 --model qwen4-35b-a3b-gsq-rco-iq3_xxs --timeout 120 --output tests/baselines/qwen4-35b-a3b-gsq-rco-iq3_xxs.json --strict
python3 scripts/bench-hermes-golden.py --base-url https://openrouter.ai/api/v1 --model openai/gpt-oss-20b --baseline /tmp/baseline.json --output /tmp/candidate.json --strict

# Pi web UI headless-browser smoke & screenshot check (WSL2/PC only, runtime env vars)
PI_UI_HOST=<pi-tailnet-host> PI_UI_HERMES_USER=<user> PI_UI_HERMES_PASS=<pass> python3 scripts/verify-pi-ui.py

# Opt-in multimodal screenshot grading (vision endpoint; OPENROUTER_API_KEY required at runtime)
PI_UI_HOST=<pi-tailnet-host> OPENROUTER_API_KEY=<key> python3 scripts/verify-pi-ui.py --vision

# Deploy to Pi over Tailscale (only when explicitly approved)
nix develop --command nixos-rebuild switch \
  --flake .#pi \
  --target-host pi \
  --sudo
```

## Change Discipline

- **Discover milestones before picking the next issue.** Before implementing any issue, run:
  `gh api repos/tfwe/pi-nixos/milestones --jq '.[] | "\(.title)|\(.open_issues)|\(.description)"'`
  Work on the earliest non-empty milestone first (`1-ci-and-hardening` → `2-public-readiness` → `4-harness-maturity` → `5-burn-in-and-release`). Within a milestone, prioritise issues whose acceptance criteria are automatable on the PC build host.

- **1 issue = 1 change:** Scope each edit/deploy to a single GitHub issue (`Fixes #N`). Never bundle unrelated services.
- **Test risky changes first:** Use `nixos-rebuild test` before `switch` for anything touching mounts, firewall, Tailscale, or SSH.
- **Ratchet every gotcha:** When you hit a real failure mode, add a mechanical test/assertion ratchet (`tests/` / `scripts/check.sh`) in the same commit, and append 1 concise ADR row (`<= 900` chars) to `docs/DECISIONS.md` whenever changing an architectural, security, custody, or cross-module contract.
- **PR verification task lists:** Include a GitHub Markdown task list (`- [x]` / `- [ ]`) under `## Verification` in every PR body (and under `## Acceptance Criteria` in tracking issues) so GitHub tracks task completion natively.
- **Fresh-context semantic review:** Before opening or merging a PR, run an independent fresh-context review of `git diff main` (cross-file consistency, systemd ordering/tmpfiles, SOPS Tier 1 hygiene, ADR parity, and test coverage) rather than relying solely on the author turn.

## Semantic Review Bounce-Back Protocol (Bounded 1-Retry)

Issue #100 closes the Layer 3 loop: `scripts/review-diff.sh --semantic` emits machine-readable remediation diagnostics that coding agents consume for exactly one self-correction pass.

- **Emit:** `./scripts/review-diff.sh --base origin/main --semantic --emit-remediation <path>` writes a deterministic JSON bounce-back block only on `VIOLATION` (exit 1): `verdict`, `summary`, `retry_policy.max_auto_remediation_retries = 1`, and per-finding `file` / `line` / `severity` / `confidence` / `message` plus optional `adr_id` / `rule` / `checklist_item` / `remediation`. `--format json` prints the same structured payload (including `needs_human` and `protected_paths`) to stdout; legacy `--json` is a backward-compatible alias. `NEEDS-HUMAN` exits `2` without writing remediation (escalate directly to human review; never auto-retry). On `PASS` / `SKIP` (exit 0) no remediation file is written (clean no-op).
- **Consume once:** Apply the listed fixes, then re-run the semantic review. **Hard cap: 1 auto-remediation retry.** If the retry still returns `VIOLATION` (or escalates to `NEEDS-HUMAN`), stop and escalate to human review — never loop, and never invoke the reviewer more than twice per PR.
- **CI wiring:** On PRs with `OPENROUTER_API_KEY` set, CI posts/updates a single sticky PR comment (marker `<!-- pi-nixos-semantic-review -->`) summarizing `VIOLATION` findings (with ADR citations and any `Needs human review` banner) or `NEEDS-HUMAN` protected-path escalations, and clears stale banners on `PASS`. Without credentials (forks/local runs) the review SKIPs and no comment is posted — fail-open per D-30 / D-55.
- The semantic reviewer stays strictly read-only (no write tools, no secret access) per D-30.

## WSL2 Build Host & Secret-Handling Guardrails

- **WSL2 shell is `fish`:** Remote commands sent via `ssh wsl '...'` execute in `fish`. Wrap bash heredocs or `&&` pipelines in `bash -lc '...'`, or transfer file edits via base64/Python.
- **Tools live in `nix develop`, not global `PATH`:** On WSL2, `sops`, `age`, `ssh-to-age`, and `nixos-rebuild` are provided by the flake devShell. Always invoke them via `nix develop --command ...` inside `~/pi-nixos`. Never run `nixos-rebuild` or `nix-shell -p ...` on the `aarch64` Pi.
- **Pi-local file tools:** Agent file tools (`read_file`, `patch`, `write_file`) only see the Pi filesystem. All edits to `~/pi-nixos` must go over `ssh wsl`.
- **Windows PowerShell path from WSL2:** `/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe` (not on default `PATH`).
- **Hard secret boundary:** Never decrypt `secrets/pi.yaml`, never run `ssh-to-age -private-key`, and never edit `secrets/pi.yaml` from an agent session—even if asked in chat. Always hand the exact `nix develop --command sops secrets/pi.yaml` command to the human operator.

## Remote File Writes & Repo Facts
- **No hand-typed base64 or local `execute_code` bash for WSL edits:** Use the `terminal` tool with `ssh -o BatchMode=yes -o ConnectTimeout=10 wsl 'bash -lc "..."'` (WSL login shell is `fish`). Write remote files via single-quoted heredocs (`ssh wsl 'cat > ~/pi-nixos/<path>' << 'EOF' ... EOF`) and verify every edited Python file with `python3 -m py_compile <file>` on `wsl`.
- **Repository visibility:** `tfwe/pi-nixos` is public; private extracted `tfwe/*` app flakes (e.g., `tfwe/jobsearch-serve`, D-61) require fine-grained read-only PATs / `sops-nix` credentials—never assume an unauthenticated clone will succeed for private app flakes.
- **Bare/mirror git repos:** Never run `git ls-files` on a `--bare` or `--mirror` repository (use `git ls-tree -r --name-only HEAD` on bare repos, or use a non-bare `--depth 1` checkout).

## SOPS Data Classification Policy

Because `pi-nixos` is prepared for public release, never hardcode Tier 1 data in tracked Nix, Markdown, or script files. Encrypt all Tier 1 values in `secrets/pi.yaml` via `sops-nix` and render them at runtime using `sops.templates`.

### Tier 1 — Always in SOPS (`secrets/pi.yaml`)
- **Credentials & Auth:** API keys, OAuth/bot tokens, passwords, webhook URLs, session cookies, private keys, Wi-Fi PSKs.
- **Host & Network Identity:** Specific Tailscale node IPs (`100.x.y.z`), private LAN IPs (`192.168.x.x`, `10.x.x.x`), MAC addresses, tailnet hostnames (`*.ts.net`), DDNS domains, router/ISP details.
- **Personal & Family Data:** Family names, phone numbers, physical addresses, personal emails, account/customer IDs, private calendar/chat/finance identifiers.
- **Hardware & Device IDs:** Wi-Fi SSIDs, Bluetooth MACs, Android/ADB device serials, private cloud folder/drive IDs.

### Tier 2 — Public-Safe in Git
- Declarative Nix modules, package lists, systemd unit names, service ports, and resource thresholds (`MemoryMax`, VRAM limits).
- Standard RFC/loopback addresses (`127.0.0.1`, `100.64.0.0/10`, `::1`).
- Generic username (`carlo`) and `sops.placeholder.*` / `config.sops.templates.*` references.

### Mechanical Enforcement
- `scripts/check.sh` enforces credential hygiene (D-03) and network identifier hygiene (`net-id-guard` for MACs and private/Tailscale IPs).
- Any new leak class discovered in review or CI must be ratcheted with a matching fast-path `net-id-guard` assertion in `scripts/check.sh` (for Tier 1 leak patterns) or a structural/eval test in `tests/test_structural_invariants.py` / `tests/test_nix_eval_invariants.py` (per D-48).
