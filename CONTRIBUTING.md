# Contributing & Development Workflow

`tfwe/pi-nixos` is a **solo-maintained personal production homelab** published as a reference architecture, not a turnkey multi-hardware template. Bug reports, security notices, and small focused fixes are welcome; requests to parameterize `hosts/pi/` for other hardware or multi-user setups are out of scope.

## Solo & AI-Agent PR-Gated Workflow

All changes—whether authored by the maintainer or a coding agent following [AGENTS.md](AGENTS.md)—go through the same PR-gated pipeline:

1. **Branch & Draft PR:** Create a topic branch off `main` and open a draft pull request (`gh pr create --draft`). Direct pushes to `main` are blocked by branch rules.
2. **Tier-1 Secret Hygiene:** Never commit credentials, specific Tailscale/LAN IPs, MAC addresses, or personal identifiers outside `secrets/pi.yaml` (see [SECURITY.md](SECURITY.md)).
3. **ADR-to-Ratchet Discipline:** Whenever a PR fixes a new failure mode or introduces a security/reliability boundary, add both a binding ADR row in [ARCHITECTURE.md](ARCHITECTURE.md) and a mechanical check in `scripts/check.sh` (plus unit tests under `tests/` where applicable).
4. **Local Verification Gates:** Run both gates before marking a PR ready for review:

```bash
nix develop --command ./scripts/check.sh
./scripts/review-diff.sh --base main
```

5. **CI & Merge:** Wait for all GitHub Actions checks (including `gitleaks`, static linters, `pytest`, and `review-diff.sh`) to pass, then squash-merge into `main`.

If you are studying this repository for your own NixOS host, treat `ARCHITECTURE.md` and `modules/*.nix` as reference patterns rather than a drop-in flake—`.sops.yaml`, `secrets/pi.yaml`, and `hosts/pi/configuration.nix` are intentionally pinned to the maintainer's hardware.
