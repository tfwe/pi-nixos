# Contributing

`pi-nixos` is a solo-maintained personal NixOS infrastructure repository published as a reference architecture. Bug reports, security notices, and small focused pull requests are welcome, though feature requests outside the maintainer's hardware and workflow scope may be declined.

## Forking for Your Own Hardware

If you adapt this flake for your own Raspberry Pi 4B:

1. Replace the `age` public keys in `.sops.yaml` with your own operator key and Pi host SSH key (`ssh-to-age`).
2. Create your own encrypted `secrets/pi.yaml` with `sops secrets/pi.yaml`.
3. Review `hosts/pi/configuration.nix` and `modules/*.nix` for host-specific mounts, Tailscale settings, and optional gated services.

## Pull Request Workflow

- Open a Pull Request targeting `main` (direct pushes to `main` are blocked by branch rules).
- Keep commits and PR descriptions free of Tier-1 data (credentials, specific Tailscale/LAN IPs, MAC addresses, or personal identifiers).
- Run the full repository verification gate before marking a PR ready for review:

```bash
nix develop --command ./scripts/check.sh
```

- When fixing a new failure mode or invariant violation, add a matching ADR row in `ARCHITECTURE.md` and an automated check in `scripts/check.sh`.
