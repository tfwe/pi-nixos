# whatsapp-spike-listener App-Flake Spec (Phase 3, ADR D-54)

Spec-only draft for Issue #36 (Milestone #2, Phase 3). This PR adds the spec
document and parity fixtures only. The external repo `tfwe/whatsapp-spike-listener`,
the `flake.nix` input wiring, the `modules/comms.nix` cutover, the
`modules/watchdogs.nix` update, and the next sequential ADR in `docs/DECISIONS.md`
(not yet recorded; it lands in the wiring PR) are human WSL2 steps in the follow-up wiring PR.
Aligned 1:1 with `docs/app-flake-contract.md` (ADR D-54); mirrors the Phase 2
`docs/digest-board-flake-spec.md` and `docs/jobsearch-serve-flake-spec.md`
pattern.

## 1. Required flake outputs

- `packages.aarch64-linux.default` and `packages.x86_64-linux.default`: the
  whatsapp-spike-listener application (ADR D-42), built offline with
  `pkgs.buildNpmPackage`.
- `checks.default`: build check plus the `armReadOnlyGuard` fail-closed test
  (ADR D-49, Issue #36 acceptance criterion).
- `devShells.default`: development shell with the Node dependency set.
- `nixosModules.default` (`nix/module.nix`): the `services.whatsapp-spike-listener`
  wiring consumed by `tfwe/pi-nixos` (ADR D-45).
- Output visibility is TBD by the owner.

## 2. Nixpkgs pinning (ADR D-02)

    inputs.whatsapp-spike-listener.inputs.nixpkgs.follows = "nixpkgs";

No independent whatsapp-spike-listener nixpkgs pin.

## 3. Node packaging & code-vs-state split (ADR D-54 section 3)

- Packaging: `pkgs.buildNpmPackage` with a pinned `npmDepsHash`, zero network
  access during the build, targeting `aarch64-linux` and `x86_64-linux`
  (Issue #36: offline `aarch64-linux` build on the WSL2 host).
- Zero executable app code under `/var/lib/*`: the source (`listen.mjs`,
  `package.json`, `package-lock.json`) moves out of
  `/var/lib/comms/whatsapp-spike/` into an immutable Nix store path; the
  imperative `listen.mjs` and `node_modules` are removed after
  `nixos-rebuild switch` (Issue #36 acceptance criterion).
- Mutable runtime state stays in `/var/lib/comms/whatsapp-spike/` (Baileys
  auth/session files) and `/var/lib/comms/whatsapp-spike/state/whatsapp_chats.json`,
  declared via `tmpfiles.d` (`0750 comms comms`, mirroring the existing
  `modules/comms.nix` rules) and `ReadWritePaths = [ "/var/lib/comms/whatsapp-spike" ]`.
- The existing Baileys session in `/var/lib/comms/whatsapp-spike/` must survive
  the migration without credential invalidation (no re-pairing, no session wipe).
- Broad `/var/lib/hermes` is strictly forbidden in `ReadWritePaths` (ADR D-45).
- `gitleaks`-clean: zero WhatsApp session tokens, phone numbers, or chat logs
  are committed (Tier 1 hygiene; session material lives only on the Pi under
  `/var/lib/comms/whatsapp-spike/`).

## 4. Host integration & D-06 read-only contract (ADR D-06, D-42, D-45, D-49)

Grounded in the current `modules/comms.nix` unit:

- Dedicated unprivileged system user `comms` (`User = "comms"`,
  `Group = "comms"`; never `carlo`, never supplementary group `hermes`).
- `WorkingDirectory = "/var/lib/comms/whatsapp-spike"` (Baileys auth/session
  and `state/` live there).
- Service ordering & restart: `after = [ "network-online.target" ]`,
  `wants = [ "network-online.target" ]`, `Restart = "on-failure"`,
  `RestartSec = 15`.
- Mandatory environment:
  `WHATSAPP_READ_ONLY=1`, `ARM_READ_ONLY_GUARD=1`,
  `HERMES_HOME=/var/lib/comms/whatsapp-spike`,
  `PATH=/run/current-system/sw/bin`.
- `armReadOnlyGuard` must reject all outbound messages fail-closed: the D-06
  read-only invariant is permanent and outbound WhatsApp send capability is a
  permanent non-goal. The `checks.default` `armReadOnlyGuard` test (Issue #36)
  asserts fail-closed behavior when the env invariants are missing or zero.

## 5. Security and sandbox parity (ADR D-42 / D-45 / D-49 / D-54)

All 16 baseline directives from `docs/app-flake-contract.md` section 5 apply
with ZERO hardware exemptions. `PrivateDevices = true` is strictly required
(whatsapp-spike-listener needs no raw device access):

| Directive | whatsapp-spike-listener exception |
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
- Parity is asserted by `assert_whatsapp_spike_listener_service_parity` and
  `WhatsappSpikeListenerFixtureParityTest` in `tests/test_nix_eval_invariants.py`
  (fixture mode here; live composed-config assertion in the wiring PR).

## 6. Acceptance criteria mapping (Issue #36) & PR B handoff

Issue #36 acceptance criteria:

1. Offline `aarch64-linux` `pkgs.buildNpmPackage` build with pinned
   `npmDepsHash` (section 3).
2. Fail-closed `armReadOnlyGuard` test in `checks.default` (sections 1, 4).
3. `gitleaks`-clean: zero session tokens, phone numbers, or chat logs (section 3).
4. `./scripts/check.sh` green, then live `nixos-rebuild test` with the Baileys
   session intact (sections 3, 4).
5. Imperative `listen.mjs` and `node_modules` removed post-switch (section 3).

PR B handoff (human WSL2 steps):

1. Read-only inspect and extract `/var/lib/comms/whatsapp-spike/` from the Pi,
   scrub Tier 1 data, and create `tfwe/whatsapp-spike-listener`.
2. Wire `inputs.whatsapp-spike-listener` in `tfwe/pi-nixos` `flake.nix` with
   `inputs.whatsapp-spike-listener.inputs.nixpkgs.follows = "nixpkgs"`, cut over
   `modules/comms.nix`, and move `whatsapp-spike-listener` out of
   `check_if_staged` into the active unit loop in `modules/watchdogs.nix`.
3. Add the live parity test in `tests/test_nix_eval_invariants.py`, record
   the next sequential ADR in `docs/DECISIONS.md`, and deploy via `nixos-rebuild test` then
   `nixos-rebuild switch`.

## 7. Rejected alternatives

- Keeping imperative `/var/lib/comms/whatsapp-spike/listen.mjs` +
  `node_modules` (ADR D-54 section 3: zero executable app code under
  `/var/lib/*`).
- Granting outbound WhatsApp send capability (ADR D-06: the read-only
  invariant is permanent; send is a permanent non-goal).
- Granting the `hermes` group membership or broad `/var/lib/hermes` access
  (ADR D-45).
- Relaxing `PrivateDevices = true`: no hardware exemption applies to
  whatsapp-spike-listener (ADR D-42).
- Per-flake unpinned `nixpkgs` (ADR D-02).