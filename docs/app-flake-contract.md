# Standalone App-Flake Contract (ADR D-54)

Canonical contract for extracting `tfwe/*` Pi services into standalone app
flakes: `digest-board`, `jobsearch-serve`, `whatsapp-spike-listener`, and
`govee-lights`, and `llm-arbiter`. `tests/test_structural_invariants.py` checks that this contract doc exists and
contains the required clauses; `tests/test_nix_eval_invariants.py` validates
composed `nixosConfigurations.pi.config` evals for imported app flakes
(`govee-lights`, `digest-board`, `jobsearch-serve`, `llm-arbiter`) plus fixture baselines
for unextracted apps (`whatsapp-spike-listener`).

## 1. Required flake outputs

Every app flake must expose, for both `aarch64-linux` and `x86_64-linux`:

- `packages.aarch64-linux.default` and `packages.x86_64-linux.default`
- `checks.default` (build and sandbox-parity checks)
- `devShells.default` (lint/test toolchain)
- `nixosModules.default` (the service module consumed by `tfwe/pi-nixos`)

## 2. Nixpkgs pinning (ADR D-02)

The consumer always wires the app's nixpkgs to the host pin so
`aarch64-linux` closures stay cached and unified:

    inputs.<app>.inputs.nixpkgs.follows = "nixpkgs";

Per-flake unpinned `nixpkgs` is rejected: it duplicates `aarch64-linux`
closure downloads and can silently diverge from the host system.

## 3. Code-vs-state split

- Zero executable app code under `/var/lib/*`. Entrypoints, scripts, and
  assets come only from immutable Nix store paths.
- Mutable runtime state is scoped to dedicated `/var/lib/<service>` paths
  (e.g. `/var/lib/comms/digest-board`, `/var/lib/jobsearch`), declared via
  `tmpfiles.d` and `ReadWritePaths`.

## 4. Configuration and secrets boundary

- All paths, bind hosts, ports, and device IDs are passed via environment
  variables or config-file paths rendered by `sops-nix` (`sops.templates`
  from `secrets/pi.yaml`), never baked into the flake.
- Zero Tier 1 identifiers (LAN IPs, Tailscale host IPs, MAC addresses,
  tokens, personal data) in app flakes or Git. Bind hosts use
  `sops.placeholder.pi_tailscale_ip` or `127.0.0.1`; never `0.0.0.0`.

## 5. Security and sandbox parity baseline (ADR D-42 / D-45 / D-49)

Every extracted service module must set, at minimum:

| Setting | Required value |
| :--- | :--- |
| `User` | dedicated unprivileged system user, never `carlo` |
| `ProtectSystem` | `"strict"` |
| `ProtectHome` | `true` |
| `PrivateTmp` | `true` |
| `PrivateDevices` | `true` (exempt only for BLE/USB hardware, with a documented ADR) |
| `NoNewPrivileges` | `true` |
| `UMask` | `"0027"` |
| `CapabilityBoundingSet` | `""` |
| `AmbientCapabilities` | `""` |
| `RestrictNamespaces` | `true` |
| `RestrictRealtime` | `true` |
| `ProtectKernelLogs` | `true` |
| `ProtectClock` | `true` |
| `ProtectHostname` | `true` |
| `SystemCallArchitectures` | `"native"` |
| `OnFailure` | `[ "watchdog-alert@%n.service" ]` |

The helper `assert_app_flake_service_sandbox_parity` in
`tests/test_nix_eval_invariants.py` validates this baseline against composed
`nixosConfigurations.pi.config` evals for imported app flakes (`govee-lights`,
`digest-board`, `jobsearch-serve`) and fixture baselines for unextracted apps
(`whatsapp-spike-listener`; see section 6).

## 6. Invariant parity enforcement

Once an app flake is imported, `tfwe/pi-nixos` must evaluate
`scripts/nix-invariants.nix` against the composed
`nixosConfigurations.pi.config` and call `assert_app_flake_service_sandbox_parity`
on each app unit.

## 7. Infra-vs-app boundary

- Small Pi-specific glue and watchdog scripts stay inline in `tfwe/pi-nixos`
  via `pkgs.writers` (e.g. `hermes-state-snapshot.py`, `watchdog-alert@.service`).
- Standalone multi-file services extract into app flakes (`digest-board`,
  `jobsearch-serve`, `whatsapp-spike-listener`, `govee-lights`, `llm-arbiter`).

Rejected alternatives: monorepo bundling of private/standalone apps into
`tfwe/pi-nixos`; unverified external `nixosModules` bypassing
`scripts/nix-invariants.nix`; per-flake unpinned `nixpkgs`.
