# AGENTS.md — `~/pi-nixos`

**Code-precedence rule:** If any prose document conflicts with working Nix files or `./scripts/check.sh`, trust the code and passing checks, then update the stale doc.

## Task -> File Routing Table

| If you need to... | Read / Run |
| :--- | :--- |
| Understand *why* a choice was made or what was rejected | `ARCHITECTURE.md` |
| Deploy, rollback, or edit encrypted secrets | `README.md` |
| Verify any change before commit or deploy | `./scripts/check.sh` |
| Edit Pi 4 OS, networking, swap, or mounts | `hosts/pi/configuration.nix` |
| Edit flake inputs, outputs, or WSL2 devShell | `flake.nix` |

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

# Deploy to Pi over Tailscale (only when explicitly approved)
nix develop --command nixos-rebuild switch \
  --flake .#pi \
  --target-host carlo@<TAILSCALE_IP_1> \
  --sudo
```

## Change Discipline

- **Discover milestones before picking the next issue.** Before implementing any issue, run:
  `gh api repos/tfwe/pi-nixos/milestones --jq '.[] | "\(.title)|\(.open_issues)|\(.description)"'`
  Work on the earliest non-empty milestone first (`1-ci-and-hardening` → `2-public-readiness` → `3-burn-in-and-release`). Within a milestone, prioritise issues whose acceptance criteria are automatable on the PC build host.

- **1 issue = 1 change:** Scope each edit/deploy to a single GitHub issue (`Fixes #N`). Never bundle unrelated services.
- **Test risky changes first:** Use `nixos-rebuild test` before `switch` for anything touching mounts, firewall, Tailscale, or SSH.
- **Ratchet every gotcha:** When you hit a real failure mode, add 1 row to `ARCHITECTURE.md` (ADRs) and 1 assertion to `scripts/check.sh` in the same commit.

## WSL2 Build Host & Secret-Handling Guardrails

- **WSL2 shell is `fish`:** Remote commands sent via `ssh wsl '...'` execute in `fish`. Wrap bash heredocs or `&&` pipelines in `bash -lc '...'`, or transfer file edits via base64/Python.
- **Tools live in `nix develop`, not global `PATH`:** On WSL2, `sops`, `age`, `ssh-to-age`, and `nixos-rebuild` are provided by the flake devShell. Always invoke them via `nix develop --command ...` inside `~/pi-nixos`. Never run `nixos-rebuild` or `nix-shell -p ...` on the `aarch64` Pi.
- **Pi-local file tools:** Agent file tools (`read_file`, `patch`, `write_file`) only see the Pi filesystem. All edits to `~/pi-nixos` must go over `ssh wsl`.
- **Windows PowerShell path from WSL2:** `/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe` (not on default `PATH`).
- **Hard secret boundary:** Never decrypt `secrets/pi.yaml`, never run `ssh-to-age -private-key`, and never edit `secrets/pi.yaml` from an agent session—even if asked in chat. Always hand the exact `nix develop --command sops secrets/pi.yaml` command to the human operator.

## Remote File Writes & Repo Facts
- **No hand-typed base64 or local `execute_code` bash for WSL edits:** Use the `terminal` tool with `ssh -o BatchMode=yes -o ConnectTimeout=10 wsl 'bash -lc "..."'` (WSL login shell is `fish`). Write remote files via single-quoted heredocs (`ssh wsl 'cat > ~/pi-nixos/<path>' << 'EOF' ... EOF`) and verify every edited Python file with `python3 -m py_compile <file>` on `wsl`.
- **Repository visibility:** `tfwe/pi-nixos` is private until Issue `#20`. Any Pi-side GitHub fetch/clone must use a `sops-nix` token or deploy key—never assume an unauthenticated HTTPS clone will succeed.
- **Bare/mirror git repos:** Never run `git ls-files` on a `--bare` or `--mirror` repository (use `git ls-tree -r --name-only HEAD` on bare repos, or use a non-bare `--depth 1` checkout).
