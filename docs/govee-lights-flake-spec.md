# govee-lights App-Flake Spec (Phase 1, ADR D-54)

> **Status:** Implemented and wired live in ADR D-56 (`docs/DECISIONS.md`, `flake.nix`, `modules/govee-lights.nix`). Retained as the Phase 1 spec reference.

Standalone flake contract for extracting the Govee lights service into
`tfwe/govee-lights`, aligned 1:1 with `docs/app-flake-contract.md` (ADR D-54).
Phase 1 is spec-only: this PR adds the contract and parity fixtures; the
external repo, flake input wiring, and SOPS keys are human WSL2 steps
(see section 8).

## 1. Required flake outputs

`tfwe/govee-lights` (visibility private or public: TBD by owner) must expose,
for both `aarch64-linux` and `x86_64-linux`:

- `packages.aarch64-linux.default` and `packages.x86_64-linux.default`
- `checks.default` (build and sandbox-parity checks)
- `devShells.default` (lint/test toolchain)
- `nixosModules.default` (the service module consumed by `tfwe/pi-nixos`)

## 2. Nixpkgs pinning (ADR D-02)

The consumer always wires:

    inputs.govee-lights.inputs.nixpkgs.follows = "nixpkgs";

Per-flake unpinned `nixpkgs` is rejected: it duplicates `aarch64-linux`
closure downloads and can silently diverge from the host pin.

## 3. Python packaging

- `buildPythonApplication` with `propagatedBuildInputs` of `bleak` and
  `dbus-fast`, plus stdlib only (`http.server`, `asyncio`, `socket`).
- `pycryptodome` is explicitly dropped: unused by the extracted service and
  adds a native closure with no consumer.
- Zero executable app code under `/var/lib/*`; entrypoints come only from
  immutable Nix store paths (contract section 3).
- Mutable runtime state, if any, stays scoped to `/var/lib/govee-lights`
  declared via `tmpfiles.d` and `ReadWritePaths` (contract section 3).

## 4. Lighting topology (settled: no Home Assistant)

The three legacy Home Assistant schedules are replaced by declarative systemd
timers or an astral scheduler inside the app flake:

| Legacy schedule | Replacement |
| :--- | :--- |
| sunrise: 4000K, 85% brightness | astral sunrise timer in `nixosModules.default` |
| sunset: magenta | astral sunset timer in `nixosModules.default` |
| 04:00: off | fixed `OnCalendar` systemd timer |

Windows `screen_ambient.py` targets the Pi directly: it calls `:8900` via
`--direct-service`; no Home Assistant dependency remains.

## 5. Hardware and transport invariants

- LAN API first (UDP 4001/4002/4003) with BLE GATT fallback.
- RGB and CCT (2700-6500K) color modes are mutually exclusive; the service
  tracks exactly one active mode per bulb.
- Throttling: 10 Hz BLE, 30 Hz LAN.
- BLE keep-alive every 4s while connected.
- On failed connect, tear down the D-Bus socket before retry.

## 6. NixOS host integration contract

- `hardware.bluetooth.enable = true` on the Pi host.
- Dedicated unprivileged system user (never `carlo`, ADR D-42) with
  `SupplementaryGroups = [ "bluetooth" ]` and system D-Bus socket access.
- Exclusive `hci0` ownership: only the govee-lights service binds the adapter.
- Port `8900` bound to the Tailscale IP via a `sops-nix` `EnvironmentFile`
  (`sops.placeholder.pi_tailscale_ip`); never `0.0.0.0`.
- Bulb LAN IPs and BLE MAC addresses render strictly via `sops-nix` from
  `secrets/pi.yaml`; zero Tier 1 identifiers in Git (contract section 4).

## 7. Security and sandbox parity (ADR D-42 / D-45 / D-49)

Every directive required by `docs/app-flake-contract.md` section 5 applies,
with these documented Bluetooth/D-Bus exceptions:

| Setting | Required value | govee-lights exception |
| :--- | :--- | :--- |
| `User` | dedicated unprivileged user, never `carlo` | none |
| `ProtectSystem` | `"strict"` | none |
| `ProtectHome` | `true` | none |
| `PrivateTmp` | `true` | none |
| `PrivateDevices` | `true` | `false` (BLE/USB hardware exemption, documented ADR) |
| `NoNewPrivileges` | `true` | none |
| `UMask` | `"0027"` | none |
| `CapabilityBoundingSet` | `""` | none |
| `AmbientCapabilities` | `""` | none |
| `RestrictNamespaces` | `true` | none |
| `RestrictRealtime` | `true` | none |
| `ProtectKernelLogs` | `true` | none |
| `ProtectClock` | `true` | none |
| `ProtectHostname` | `true` | none |
| `SystemCallArchitectures` | `"native"` | none |
| `OnFailure` | `[ "watchdog-alert@%n.service" ]` | none |
| `RestrictAddressFamilies` | baseline | must allow `AF_BLUETOOTH`, `AF_UNIX`, `AF_INET` |
| `PrivateNetwork` | baseline | `false` (LAN UDP 4001-4003 and system D-Bus need host network) |

The fixture test `GoveeLightsFixtureParityTest` and live eval test
`test_govee_lights_live_module_parity` in `tests/test_nix_eval_invariants.py`
validate this baseline: it passes with a
dedicated user, `SupplementaryGroups` including `bluetooth`, and the sandbox
settings above; it fails on `User=carlo`, a missing `bluetooth` group, or
weakened `ProtectHome`, `ProtectSystem`, `NoNewPrivileges`, or `PrivateTmp`.

## 8. Human handoff checklist (completed in ADR D-56)

1. Create the external `tfwe/govee-lights` repository (visibility TBD by owner).
2. Add the flake input in `tfwe/pi-nixos` `flake.nix` with
   `inputs.govee-lights.inputs.nixpkgs.follows = "nixpkgs"`.
3. Add SOPS keys (bulb LAN IPs, BLE MACs, Tailscale bind IP) in
   `secrets/pi.yaml`.
4. Enable `hardware.bluetooth.enable = true` in `hosts/pi/configuration.nix`.
5. From the WSL2 PC: `nixos-rebuild test` then `nixos-rebuild switch`.

Rejected alternatives: Home Assistant as a lighting dependency; monorepo
bundling of `govee-lights` into `tfwe/pi-nixos`; per-flake unpinned `nixpkgs`.
