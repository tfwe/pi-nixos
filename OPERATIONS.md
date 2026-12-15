# OPERATIONS.md — `pi-nixos` Operator Runbook

Day-to-day WSL2 build, deployment, SOPS secret management, benchmark, and rollback procedures for the Raspberry Pi 4B NixOS host (`pi`).

> **Host-role invariant (`D-01`):** Run all Nix builds, evaluations, tests, and `sops` edits from `~/pi-nixos` on the Ubuntu WSL2 PC (`x86_64`). Never build Nix closures natively on the Pi 4B (`aarch64`, 3.7 GiB RAM).
>
> **Shell & devShell note:** On WSL2, `nixos-rebuild`, `sops`, `age`, `ssh-to-age`, `ruff`, `mypy`, `shellcheck`, and `statix` are provided by `flake.nix` (`devShells.x86_64-linux.default`) rather than global `PATH`. Always invoke them via `nix develop --command ...` inside `~/pi-nixos`. If your interactive shell is `fish`, run multi-line `bash` snippets inside `bash -lc '...'` or via a script.

## 1. Pre-Commit & Pre-Deploy Verification Gate

Always stage new files (`git add <file>`) before running `nix eval` or `nixos-rebuild`—Nix flakes silently ignore untracked files.

```bash
# Master verification gate (static checks, SAST/lint/mypy, pytest, nix eval invariants, net-id-guard)
./scripts/check.sh

# Run repo test suite explicitly via devShell
nix develop --command pytest -q tests

# Pre-PR cross-file diff review
./scripts/review-diff.sh --base origin/main

# Opt-in fresh-context semantic PR diff review (requires OPENROUTER_API_KEY)
./scripts/review-diff.sh --base origin/main --semantic
```

## 2. Remote Deployment (WSL2 -> Pi over Tailscale)

Preflight SSH reachability before deploying so an unreachable Pi fails fast:

```bash
ssh -o BatchMode=yes -o ConnectTimeout=8 "${PI_HOST:-pi}" true
```

### Stage Without Changing Default Boot Entry (`test`)
Use `test` first for any change touching mounts, firewall, Tailscale, SSH, or SOPS/user ownership (reverts cleanly on reboot):

```bash
nix develop --command nixos-rebuild test \
  --flake .#pi \
  --target-host "${PI_HOST:-pi}" \
  --sudo
```

### Activate and Persist Across Reboots (`switch`)
Run `switch` only after `./scripts/check.sh` passes and `test` is verified live:

```bash
nix develop --command nixos-rebuild switch \
  --flake .#pi \
  --target-host "${PI_HOST:-pi}" \
  --sudo
```

## 3. Encrypted Secrets (`sops-nix` + `age`)

All Tier-1 values (API keys, bot tokens, passwords, private/Tailscale host IPs, MAC addresses, device serials, personal identifiers) live exclusively in `secrets/pi.yaml`.

```bash
# Edit encrypted secrets interactively
nix develop --command sops secrets/pi.yaml

# Re-encrypt secrets/pi.yaml after adding or rotating keys in .sops.yaml
nix develop --command sops updatekeys secrets/pi.yaml
```

### Offline Key Backups (Keep Outside Git)
1. **WSL2 operator `age` private key:** `~/.config/sops/age/keys.txt`
2. **Pi SSH host key (used by `sops-nix` at boot):** `/etc/ssh/ssh_host_ed25519_key`

Never commit plaintext secrets, `.env` files, or private keys to Git.

## 4. Benchmarks & Headless UI Verification

### Golden Behavioral Replay Benchmark (`D-27`, `D-35`, `D-37`)
```bash
# Offline dry-run gate (zero tokens; validates 20-case schema and committed baselines)
python3 scripts/bench-hermes-golden.py --dry-run --strict

# Live local model baseline (keep base_url loopback for Tier-2-safe committed baselines)
python3 scripts/bench-hermes-golden.py \
  --base-url http://127.0.0.1:8081/v1 \
  --model qwen4-35b-a3b-gsq-rco-iq3_xxs \
  --timeout 120 \
  --output tests/baselines/qwen4-35b-a3b-gsq-rco-iq3_xxs.json \
  --strict

# Compare a candidate model against a baseline
python3 scripts/bench-hermes-golden.py \
  --base-url https://openrouter.ai/api/v1 \
  --model openai/gpt-oss-20b \
  --baseline /tmp/baseline.json \
  --output /tmp/candidate.json \
  --strict
```

### Pi Web UI Smoke & Vision Check (`D-38`)
Runs on WSL2/PC only (requires local Playwright + Chromium; never runs on the Pi or GitHub Actions):

```bash
# Zero-token DOM smoke + screenshot capture
PI_UI_HOST=<pi-tailnet-host> \
PI_UI_HERMES_USER=<user> \
PI_UI_HERMES_PASS=<pass> \
python3 scripts/verify-pi-ui.py

# Opt-in multimodal screenshot grading (requires OPENROUTER_API_KEY at runtime)
PI_UI_HOST=<pi-tailnet-host> \
OPENROUTER_API_KEY=<key> \
python3 scripts/verify-pi-ui.py --vision
```

## 5. Live Pi Inspection & Rollback

### Read-Only Live Inspection
Prefer `/etc/host-manifest.md`, `systemctl`, and `journalctl` over ad-hoc filesystem scans (never recursively `grep` or `find` inside `/nix/store/`):

```bash
ssh pi 'cat /etc/host-manifest.md'
ssh pi 'systemctl --failed --no-pager'
ssh pi 'systemctl status supermemory digest-board jobsearch-serve govee-lights hermes-gateway hermes-dashboard photoprism samba-smbd --no-pager'
# Optional conditional service (active only when /var/lib/comms/whatsapp-spike/listen.mjs is staged):
# ssh pi 'systemctl status whatsapp-spike-listener --no-pager'
ssh pi 'journalctl -u hermes-gateway -n 50 --no-pager'
```

For one-off CLI tools on the Pi, use `nix run nixpkgs#<pkg> -- <args>` or `nix shell nixpkgs#<pkg> -c <cmd>` rather than `nix-env` or `nix profile install`.

### Supermemory SSD Write-Amplification Monitoring (`D-82`)
The upstream `supermemory-server` binary writes ~1.6–1.9 GB/hr to `/mnt/ssd` in steady state. Per-file attribution requires root (process fd inspection), so the workload is bounded instead of diagnosed further:

- `IOAccounting = true` and `IOWriteBandwidthMax = "/mnt/ssd 2M"` on `supermemory.service` act as a **burst ceiling** (~7.2 GB/hr max): the 2M rate caps peak write spikes (e.g., vacuum/WAL bursts) without throttling steady-state writes (~1.6–1.9 GB/hr), which stay well under the ceiling.
- `ai-mem-ingest.timer` runs `OnUnitActiveSec = "15min"` (`900s`) to slow the ingest write bursts; `hermes-watchdog` enforces a liveness threshold of `check_timer_liveness "ai-mem-ingest" 2400` (2×900s + 600s margin) so a missed ingest tick is flagged before it compounds write amplification.

Read-only monitoring (no writes to the SSD required):

```bash
ssh pi 'systemctl status supermemory --no-pager'   # unit state + IO accounting counters
ssh pi 'systemctl show supermemory -p IOAccounting -p IOWriteBandwidthMax -p MainPID'
ssh pi 'cat /proc/diskstats | grep nvme'           # aggregate NVMe write sectors (subtract before/after delta)
```

Do not attribute the write volume to specific internal files (e.g., WAL or vacuum logs); that data is root-only and unverified.

### Rollback Procedures
- **NixOS generation rollback:**
  ```bash
  ssh pi 'sudo nixos-rebuild switch --rollback'
  ```
  (Or select the previous generation from the extlinux boot menu.)
- **Physical rollback (`D-09`):** The legacy Debian 13 SD card is preserved untouched as a cold physical fallback; `/mnt/ssd` mounts non-destructively (`nofail`).

### Supermemory Disaster Recovery & Restore
Supermemory PGlite database state (`data`, `embedding-plan.json`, `instance-id`) is backed up every 6 hours via `modules/ai-mem/ai-mem-backup-drive.py` to Google Drive under `supermemory-backups/`, encrypted with `age` to recipients configured in `.sops.yaml`. Archives are named `supermemory-data-YYYYMMDDTHHMMSSZ.tar.gz.age` alongside `_LATEST.json` (`archive_sha256`, `data_sha256`, `files`).

1. Download the target `supermemory-data-YYYYMMDDTHHMMSSZ.tar.gz.age` (and `_LATEST.json` for checksum verification) from Google Drive `supermemory-backups/`.
2. Decrypt locally on WSL2 and inspect the tarball:
   ```bash
   nix develop --command age -d -i ~/.config/sops/age/keys.txt -o /tmp/supermemory-data.tar.gz /tmp/supermemory-data-YYYYMMDDTHHMMSSZ.tar.gz.age
   tar -tzf /tmp/supermemory-data.tar.gz
   ```
3. Copy `/tmp/supermemory-data.tar.gz` to the Pi, stop `supermemory.service`, verify `/mnt/ssd` is mounted, move existing `/mnt/ssd/supermemory/data` aside as a rollback copy, extract into `/mnt/ssd/supermemory/data`, restore `aimem:aimem` ownership and file modes, and delete `/tmp/supermemory-data.tar.gz`:
   ```bash
   scp /tmp/supermemory-data.tar.gz "${PI_HOST:-pi}:/tmp/supermemory-data.tar.gz"
   ssh "${PI_HOST:-pi}" '
     set -euo pipefail
     sudo systemctl stop supermemory
     sudo mountpoint -q /mnt/ssd
     if [ -d /mnt/ssd/supermemory/data ]; then
       sudo mv /mnt/ssd/supermemory/data "/mnt/ssd/supermemory/data.bak.$(date +%s)"
     fi
     sudo mkdir -p /mnt/ssd/supermemory/data
     sudo tar -xzf /tmp/supermemory-data.tar.gz -C /mnt/ssd/supermemory/data
     sudo chown -R aimem:aimem /mnt/ssd/supermemory/data
     sudo chmod 0750 /mnt/ssd/supermemory/data
     sudo chmod 0600 /mnt/ssd/supermemory/data/data /mnt/ssd/supermemory/data/embedding-plan.json
     sudo chmod 0644 /mnt/ssd/supermemory/data/instance-id
     sudo rm -f /tmp/supermemory-data.tar.gz
   '
   ```
4. Start `supermemory.service` and verify HTTP liveness on `127.0.0.1:6767`:
   ```bash
   ssh "${PI_HOST:-pi}" '
     sudo systemctl start supermemory
     sudo systemctl status supermemory --no-pager
     curl -fsS -m 5 http://127.0.0.1:6767/
   '
   ```

## 6. GitHub PR Workflow

`main` is protected by a GitHub Branch Ruleset (PR required, `ci` status check required, no direct pushes, no force-pushes, no branch deletions).

1. Create a feature branch from `origin/main` (one issue/change per branch).
2. Run `./scripts/check.sh` and `./scripts/review-diff.sh --base origin/main`.
3. Open a Draft PR (`gh pr create --draft`) with a GitHub Markdown task list (`- [x]` / `- [ ]`) under `## Verification`.
4. Wait for CI (the required `ci` job running `./scripts/check.sh`, cross-file `review-diff.sh`, `gitleaks`, static linters, `nix eval`, Pi derivation instantiation, and `pytest`) alongside the separate PR-only `semantic-review` job in `.github/workflows/ci.yml` (which posts/updates a sticky review comment when `OPENROUTER_API_KEY` is configured and fails open without credentials) before marking ready and squash-merging.
