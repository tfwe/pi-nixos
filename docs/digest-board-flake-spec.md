# digest-board App-Flake Spec (Phase 2, ADR D-54)

> **Status:** Implemented and wired live in ADR D-58 (`docs/DECISIONS.md`, `flake.nix`, `modules/comms.nix`). Retained as the Phase 2 spec reference.

Spec-only draft for Issue #34 (Milestone #2, Phase 2). This PR adds the spec
document and parity fixtures only. The external repo `tfwe/digest-board`, the
`flake.nix` input wiring, the `modules/comms.nix` cutover, and the
`modules/watchdogs.nix` update are human WSL2 steps in the follow-up wiring
PR. Aligned 1:1 with `docs/app-flake-contract.md` (ADR D-54); mirrors the
Phase 1 `docs/govee-lights-flake-spec.md` pattern.

## 1. Required flake outputs

- `packages.aarch64-linux.default` and `packages.x86_64-linux.default`: the
  digest-board application (ADR D-42).
- `checks.default`: build and test checks (ADR D-49).
- `devShells.default`: development shell with the Python dependency set.
- `nixosModules.default`: the `systemd.services.digest-board` wiring consumed
  by `tfwe/pi-nixos` (ADR D-45).
- Output visibility is TBD by the owner.

## 2. Nixpkgs pinning (ADR D-02)

    inputs.digest-board.inputs.nixpkgs.follows = "nixpkgs";

No independent digest-board nixpkgs pin.

## 3. Python packaging & code-vs-state split (ADR D-54 section 3)

- Packaging: `buildPythonApplication` (or a `pkgs.python3.withPackages`
  wrapper derivation) starting from the current `commsPython` dependency set:
  `pyyaml`, `requests`, `google-api-python-client`, `google-auth`,
  `google-auth-oauthlib`, `google-auth-httplib2` + stdlib. Prune any unused
  packages when inspecting `server.py` during human extraction.
- Zero executable app code under `/var/lib/*`: the entrypoint moves from
  `/var/lib/comms/digest-board/server.py` to an immutable Nix store path.
- Mutable runtime state is scoped strictly via `tmpfiles.d` and
  `ReadWritePaths` to: `/var/lib/comms/digest-board`,
  `/var/lib/hermes/scripts`, `/var/lib/hermes/state`.
- Broad `/var/lib/hermes` is strictly forbidden in `ReadWritePaths`
  (ADR D-45).

## 4. Comms safety & host integration contract (ADR D-06, D-42, D-45, D-46)

- Dedicated unprivileged system user `comms` (`Group = "comms"`; never
  `carlo`, never in supplementary group `hermes`).
- Port `9130` on `tailscale0` (`scripts/verify-pi-ui.py` `default_port = 9130`,
  `tailscale0` firewall port `9130`).
- Bind host rendered via `sops-nix` `EnvironmentFile`
  (`sops.templates."digest-board.env"` setting
  `DIGEST_BOARD_HOST=${config.sops.placeholder.pi_tailscale_ip}`, owner/group
  `comms:comms`, mode `0400`); never `0.0.0.0`.
- Mandatory safety environment guardrails: `GMAIL_MODE=draft-only` (never
  `GMAIL_MODE=send`), `WHATSAPP_READ_ONLY=1` (never `WHATSAPP_READ_ONLY=0`),
  `WHATSAPP_SPIKE=/var/lib/comms/whatsapp-spike`, `HERMES_HOME=/var/lib/hermes`.
- Service ordering: `after = [ "network-online.target" "tailscaled.service"
  "supermemory.service" ]`, `wants = [ "network-online.target" ]`.

## 5. Security and sandbox parity (ADR D-42 / D-45 / D-49 / D-54)

All 16 baseline directives from `docs/app-flake-contract.md` section 5 apply
with ZERO hardware exemptions. `PrivateDevices = true` is strictly required
(unlike `govee-lights`, which needs `/dev/i2c-*` for BLE):

| Directive | digest-board exception |
| --- | --- |
| `User` dedicated unprivileged, never `carlo` | none (`comms`) |
| `ProtectSystem = "strict"` | none |
| `ProtectHome = true` | none |
| `PrivateTmp = true` | none |
| `PrivateDevices = true` | none (strictly required) |
| `NoNewPrivileges = true` | none |
| `UMask = "0027"` | none |
| `CapabilityBoundingSet = ""` | none |
| `AmbientCapabilities = ""` | none |
| `RestrictNamespaces = true` | none |
| `RestrictRealtime = true` | none |
| `ProtectKernelLogs = true` | none |
| `ProtectClock = true` | none |
| `ProtectHostname = true` | none |
| `SystemCallArchitectures = "native"` | none |
| `OnFailure = [ "watchdog-alert@%n.service" ]` | none |

- The legacy imperative `modules/comms.nix` unit does not yet set `OnFailure`;
  the extracted `nixosModules.default` closes this gap.
- Parity is asserted by `assert_digest_board_service_parity`,
  `DigestBoardFixtureParityTest`, and `test_digest_board_live_module_parity`
  in `tests/test_nix_eval_invariants.py`.

## 6. Human handoff checklist (completed in ADR D-58)

1. Extract `/var/lib/comms/digest-board/` read-only from the Pi (as `carlo` /
   `comms` on WSL2) into `tfwe/digest-board` and prune unused `commsPython` deps.
2. Add `inputs.digest-board` to `tfwe/pi-nixos` `flake.nix` with
   `inputs.digest-board.inputs.nixpkgs.follows = "nixpkgs"`.
3. Replace the imperative `systemd.services.digest-board` block in
   `modules/comms.nix` with the imported `nixosModules.default` wiring
   (preserving `sops.templates."digest-board.env"` and port `9130`).
4. Update `modules/watchdogs.nix` (`check_if_staged
   /var/lib/comms/digest-board/server.py digest-board`) and
   `tests/test_service_user_isolation.py` / `tests/test_nix_eval_invariants.py`
   to assert live `assert_digest_board_service_parity` against composed
   `nixosConfigurations.pi.config`.
5. Record the new ADR in `docs/DECISIONS.md` and deploy from the WSL2 PC via
   `nixos-rebuild test` then `nixos-rebuild switch`.

## 7. Rejected alternatives

- Keeping executable `server.py` under `/var/lib/comms/digest-board/` (ADR D-54
  section 3: zero executable app code under `/var/lib/*`).
- Granting `comms` group membership in `hermes` or broad `/var/lib/hermes`
  write access (ADR D-45).
- Weakening `GMAIL_MODE=draft-only` or `WHATSAPP_READ_ONLY=1` (ADR D-06, D-46).
- Relaxing `PrivateDevices = true`: no hardware exemption applies to
  digest-board (ADR D-42).
- Per-flake unpinned `nixpkgs` (ADR D-02).
