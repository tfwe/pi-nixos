Closes #

## Summary
- 

## Changes
- 

## Verification
- [ ] Full `./scripts/check.sh` passed (13/13 + unit/eval tests + `nix eval` invariants + ratchets + `net-id-guard`)
- [ ] Independent fresh-context semantic review of the diff completed (cross-file consistency, systemd/security boundaries, ADR sync)
- [ ] Deployed via `nixos-rebuild test` and verified live on the Pi (if applicable)
- [ ] Added ADR row in `ARCHITECTURE.md` and assertion in `scripts/check.sh` (if fixing a new failure mode)
- [ ] No Tier 1 secrets, IPs, or personal identifiers in tracked files or PR text
