Closes #

## Summary
- 

## Changes
- 

## Verification
- [ ] Full `./scripts/check.sh` passed (13/13 + unit/eval tests + `nix eval` invariants + ratchets + `net-id-guard`)
- [ ] Independent fresh-context semantic review of the diff completed (cross-file consistency, systemd/security boundaries, ADR sync)
- [ ] Deployed via `nixos-rebuild test` and verified live on the Pi (if applicable)
- [ ] Added concise ADR row in `docs/DECISIONS.md` (if changing an architectural, security, custody, or cross-module contract) and matching test/ratchet
- [ ] No Tier 1 secrets, IPs, or personal identifiers in tracked files or PR text
