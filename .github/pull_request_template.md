Closes #

## Summary
- 

## Changes
- 

## Verification
- [ ] Full `./scripts/check.sh` passed (8/8: SOPS/net-id-guard, linters, batched `nix eval` invariants, pytest/structural suites, & D-47/D-48 parity)
- [ ] Independent fresh-context semantic review of the diff completed (cross-file consistency, systemd/security boundaries, ADR sync)
- [ ] Deployed via `nixos-rebuild test` and verified live on the Pi (if applicable)
- [ ] Added concise ADR row in `docs/DECISIONS.md` (if changing an architectural, security, custody, or cross-module contract) and matching test/ratchet
- [ ] No Tier 1 secrets, IPs, or personal identifiers in tracked files or PR text
