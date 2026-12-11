# jobsearch-serve App-Flake Spec (Phase 3, ADR D-54)

> **Status:** Implemented and wired live in ADR D-66 (CI private-flake prefetch in ADR D-61; see `docs/DECISIONS.md`). Retained as the Phase 3 spec reference.

Spec-only draft for Issue #35 (Milestone #2, Phase 3). This PR adds the spec
document and parity fixtures only. The external repo `tfwe/jobsearch-serve`,
the `flake.nix` input wiring, the `modules/comms.nix` cutover, the
`modules/watchdogs.nix` update, and ADR D-66 (now recorded in `docs/DECISIONS.md`, with CI private-flake
prefetch in ADR D-61) are completed in the wiring PR.
Aligned 1:1 with `docs/app-flake-contract.md` (ADR D-54); mirrors the Phase 2
`docs/digest-board-flake-spec.md` pattern.

## 1. Required flake outputs

- `packages.aarch64-linux.default` and `packages.x86_64-linux.default`: the
  jobsearch-serve application (ADR D-42).
- `checks.default`: build and test checks (ADR D-49).
- `devShells.default`: development shell with the Python dependency set.
- `nixosModules.default`: the `services.jobsearch-serve` wiring consumed by
  `tfwe/pi-nixos` (ADR D-45).
- Output visibility is TBD by the owner.

## 2. Nixpkgs pinning (ADR D-02)

    inputs.jobsearch-serve.inputs.nixpkgs.follows = "nixpkgs";

No independent jobsearch-serve nixpkgs pin.

## 3. Python packaging & code-vs-state split (ADR D-54 section 3)

- Packaging: `buildPythonApplication` exposing `bin/jobsearch-serve`, starting
  from the current `commsPython` dependency set: `pyyaml`, `requests`,
  `google-api-python-client`, `google-auth`, `google-auth-oauthlib`,
  `google-auth-httplib2` + stdlib. Prune any unused packages when inspecting
  the entrypoint during human extraction, and add any additional imports
  verified at that time.
- `pkgs.tectonic` is wired via `TECTONIC_BIN` (LaTeX/PDF rendering backend).
- Zero executable app code under `/var/lib/*`: the entrypoint moves from
  `/var/lib/jobsearch/jobsearch/jobsearch/serve.py` to an immutable Nix store
  path.
- Mutable runtime state is scoped strictly via `tmpfiles.d` and
  `ReadWritePaths` to: `/var/lib/jobsearch/jobsearch` (SQLite DB + `packets/`)
  and `/var/lib/jobsearch/.cache/Tectonic`.
- Broad `/var/lib/hermes` and broad `/var/lib/jobsearch` are strictly forbidden
  in `ReadWritePaths` (ADR D-45).

## 4. Host integration contract (ADR D-06, D-42, D-45, D-46, D-49)

- Dedicated unprivileged system user `jobsearch` (`Group = "jobsearch"`; never
  `carlo`, never supplementary group `hermes`). `extraGroups = [
  "hermes-shared" ]` so it can read `/var/lib/hermes-shared/resume/facts.yaml`
  (mode `0440`) without broad access.
- Port `8770` on `tailscale0` (`hosts/pi/configuration.nix` `tailscale0`
  firewall TCP port `8770`, `scripts/nix-invariants.nix`).
- Bind host rendered via `sops-nix` `EnvironmentFile`
  (`sops.templates."jobsearch-serve.env"` setting
  `JOBSEARCH_HOST=${config.sops.placeholder.pi_tailscale_ip}`, owner/group
  `jobsearch:jobsearch`, mode `0400`); never `0.0.0.0`. Optional
  `-/var/lib/jobsearch/.config/jobsearch/serve.env` override is allowed.
- Mandatory environment:
  `RESUME_FACTS_PATH=/var/lib/hermes-shared/resume/facts.yaml`,
  `TECTONIC_BIN=${pkgs.tectonic}/bin/tectonic`,
  `PATH=/run/current-system/sw/bin`.
- Service ordering & restart: `after = [ "network-online.target"
  "tailscaled.service" ]`, `wants = [ "network-online.target" ]`,
  `Restart = "on-failure"`, `RestartSec = 10`,
  `RestartPreventExitStatus = 78`.

## 5. Security and sandbox parity (ADR D-42 / D-45 / D-49 / D-54)

All 16 baseline directives from `docs/app-flake-contract.md` section 5 apply
with ZERO hardware exemptions. `PrivateDevices = true` is strictly required
(jobsearch-serve needs no raw device access):

| Directive | jobsearch-serve exception |
| --- | --- |
| `User` dedicated unprivileged, never `carlo` | none (`jobsearch`) |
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
- Parity is asserted by `assert_jobsearch_serve_service_parity`,
  `JobsearchServeFixtureParityTest`, and `test_jobsearch_serve_live_module_parity`
  in `tests/test_nix_eval_invariants.py`.

## 6. Human handoff checklist (completed in ADR D-66)

1. Read-only inspect and extract `/var/lib/jobsearch/jobsearch/` from the Pi,
   scrub Tier 1 data, and create `tfwe/jobsearch-serve`.
2. Wire `inputs.jobsearch-serve` in `tfwe/pi-nixos` `flake.nix` with
   `inputs.jobsearch-serve.inputs.nixpkgs.follows = "nixpkgs"`, cut over
   `modules/comms.nix`, and move `jobsearch-serve` out of `check_if_staged`
   into the active unit loop in `modules/watchdogs.nix`.
3. Add the live parity test in `tests/test_nix_eval_invariants.py`, record
   ADR D-66 in `docs/DECISIONS.md`, and deploy via `nixos-rebuild test` then
   `nixos-rebuild switch`.

## 7. Rejected alternatives

- Keeping executable `/var/lib/jobsearch/jobsearch/jobsearch/serve.py`
  imperative (ADR D-54 section 3: zero executable app code under `/var/lib/*`).
- Granting the `hermes` group membership or broad `/var/lib/hermes` access
  (ADR D-45).
- Binding `0.0.0.0` instead of the tailscale IP rendered by sops.
- Relaxing `PrivateDevices = true`: no hardware exemption applies to
  jobsearch-serve (ADR D-42).
- Per-flake unpinned `nixpkgs` (ADR D-02).