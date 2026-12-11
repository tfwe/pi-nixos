# Contributing & Development Workflow

`tfwe/pi-nixos` is a **solo-maintained personal production homelab** published as a reference architecture, not a turnkey multi-hardware template. Bug reports, security notices, and small focused fixes are welcome; requests to parameterize `hosts/pi/` for other hardware or multi-user setups are out of scope.

## Solo & AI-Agent PR-Gated Workflow

All changes—whether authored by the maintainer or a coding agent following [AGENTS.md](AGENTS.md)—go through the same PR-gated pipeline:

1. **Branch & Draft PR:** Create a topic branch off `main` and open a draft pull request (`gh pr create --draft`). Direct pushes to `main` are blocked by branch rules.
2. **Tier-1 Secret Hygiene:** Never commit credentials, specific Tailscale/LAN IPs, MAC addresses, or personal identifiers outside `secrets/pi.yaml` (see [SECURITY.md](SECURITY.md)).
3. **ADR-to-Ratchet Discipline:** Whenever a PR fixes a new failure mode, add a mechanical test/assertion ratchet (`tests/` / `scripts/check.sh`); when introducing or changing an architectural, security, custody, or cross-module contract, also append a concise binding ADR row in [docs/DECISIONS.md](docs/DECISIONS.md).
4. **Local Verification Gates:** Run both gates before marking a PR ready for review:

```bash
nix develop --command ./scripts/check.sh
./scripts/review-diff.sh --base main
```

5. **CI & Merge:** Wait for all GitHub Actions checks (including `gitleaks`, static linters, `pytest`, and `review-diff.sh`) to pass, then squash-merge into `main`.

If you are studying this repository for your own NixOS host, treat `ARCHITECTURE.md`, `docs/DECISIONS.md`, and `modules/*.nix` as reference patterns rather than a drop-in flake—`.sops.yaml`, `secrets/pi.yaml`, and `hosts/pi/configuration.nix` are intentionally pinned to the maintainer's hardware.

## Repository Provenance & Issue Numbering

`tfwe/pi-nixos` was originally developed and hardened in a private bring-up repository before being published cleanly as a public repository with a fresh issue counter starting at `#1`. Historical references to higher issue numbers (such as `#58`–`#107`, including `#89`, `#100`, and `#107`) in `docs/DECISIONS.md`, `AGENTS.md`, `scripts/check.sh`, and unit tests refer to that pre-public bring-up tracker. **ADR IDs (`D-01`+)** in [docs/DECISIONS.md](docs/DECISIONS.md) are the canonical, self-contained cross-reference across both eras.

## Optional Local Git Hooks (`.githooks/`)

Local Git hooks are opt-in (`git config core.hooksPath .githooks`):

- **`.githooks/pre-commit`:** Blocks commits when your local branch is behind `origin/<branch>` (bypass offline with `SKIP_SYNC_CHECK=1`).
- **`.githooks/pre-push`:** Blocks accidental direct pushes to `main`/`master` to match the PR-only workflow.
- **`.githooks/post-commit`:** Auto-pushing feature branches after commit is **disabled by default** (`D-46`). Opt in explicitly per clone with `git config --bool hooks.autoPush true` (or per command with `AUTO_PUSH=1`), and bypass anytime with `SKIP_AUTO_PUSH=1`. Protected branches (`main`/`master`) are never auto-pushed.
