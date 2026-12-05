{ config, pkgs, inputs, ... }:

let
  hermesPkg = inputs.hermes-agent.packages.${pkgs.stdenv.hostPlatform.system}.default;

  # Issue #9: OS-level PATH shims for `nix-env` / `nix profile`, scoped to the
  # Hermes systemd services only. These are deny shims: this NixOS installation
  # is managed with flakes + nixos-rebuild, so the legacy per-user profile
  # workflow must fail fast with an explanatory message instead of silently
  # mutating state (or failing obscurely) inside the gateway. Injected via
  # systemd.services.<name>.path, so only these units see them: interactive
  # shells, `nix run`, and `nix shell` are untouched.
  nixDenyMsg = ''
    This NixOS installation is managed with flakes and nixos-rebuild.
    nix-env and nix profile are intentionally disabled for Hermes services.
    Use nix shell / nix run for ephemeral tools, or add packages to
    configuration.nix and rebuild the system.
  '';
  hermesNixShims = pkgs.symlinkJoin {
    name = "hermes-nix-path-shims";
    paths = [
      (pkgs.writeShellScriptBin "nix-env" ''
        echo "${nixDenyMsg}" >&2
        exit 1
      '')
      (pkgs.writeShellScriptBin "nix" ''
        if [ "$#" -ge 1 ] && { [ "$1" = "profile" ] || [ "$1" = "--profile" ]; }; then
          echo "${nixDenyMsg}" >&2
          exit 1
        fi
        exec ${pkgs.nix}/bin/nix "$@"
      '')
    ];
  };

  hermesSoul = ./hermes/SOUL.md;
  hermesSkillsCore = ../skills-core;
  hermesPlugins = ./hermes/plugins;

  hermesConfig = pkgs.writeText "hermes-config.yaml" ''
    plugins:
      enabled:
        - advanced-delegation
        - dispatch-envelope-gate
        - context-breaker
        - local-supermemory
      disabled: []
      entries: {}
      auto_apply: false
      isolation: in_process

    model:
      default: upstage/solar-mini4:free
      provider: nous
      base_url: https://inference-api.nousresearch.com/v1
      api_mode: chat_completions

    providers:
      strata-qwen4:
        api: http://<TAILSCALE_IP_3>:8081/v1
        api_key: "strata-local"
        transport: chat_completions
        request_timeout_seconds: 3600
        default_model: qwen4-35b-a3b-balanced
        models:
          qwen4-35b-a3b-balanced:
            context_length: 131072
        extra_body:
          temperature: 1.0
          top_p: 0.95
          top_k: 20
          min_p: 0.0
          presence_penalty: 0.0
          parallel_tool_calls: true
          chat_template_kwargs:
            preserve_thinking: true
            reasoning_effort: "high"

    auxiliary:
      compression:
        provider: auto
        model: ""
        extra_body:
          temperature: 0.7
          top_p: 0.80
          presence_penalty: 1.5
          chat_template_kwargs:
            enable_thinking: false
      title_generation:
        enabled: false

    compression:
      enabled: true
      threshold: 0.5
      threshold_tokens: 55000

    skills:
      creation_nudge_interval: 0
      disabled: []
      external_dirs:
        - /var/lib/hermes/skills-core
      create_dir: /var/lib/hermes/skills-mutable
      project_discovery: true

    delegation:
      max_iterations: 250
      provider: openrouter
      model: google/gemma-4-31b-it:free
      backend: model_map
      backends:
        model_map:
          options:
            - name: researcher
              description: "Free facts and source reading on a Google-hosted free endpoint; keep prompts and fetch scope small, and retry a 429 once."
              limits: "Free source reading only; keep prompts and fetch scope small, and retry a 429 once."
              provider: openrouter
              model: google/gemma-4-31b-it:free
              fallback_providers:
                - provider: openrouter
                  model: nvidia/nemotron-3-ultra-550b-a55b:free
            - name: verifier
              description: "Free-first independent reproduction by a different method; print only counts and boundary rows."
              limits: "Free-first independent reproduction by a different method; print only counts and boundary rows."
              provider: openrouter
              model: particle-ai/particle-1:free
              fallback_providers:
                - provider: openrouter
                  model: nvidia/nemotron-3-ultra-550b-a55b:free
                - provider: openrouter
                  model: z-ai/glm-5.3

            - name: lmstudio-local
              description: "Local LM Studio on Windows PC via Tailscale (no API costs, private). Models: ternary-bonsai-2-9b, ornith-1.5-35b-a3b-apex-i-nanoplus, swift-1.5-qwen3.8-27b-uncensored-mtp-val-apex-i-nanoplus-v3, ornith-1.5-9b-uncensored, text-embedding-nomic-embed-text-v1.5"
              limits: "Local inference only; no internet required; all models run on Windows PC GPU"
              provider: openai
              model: ternary-bonsai-2-9b
              base_url: http://<TAILSCALE_IP_2>:1234/v1
              api_key: "not-needed"

    file_read_max_chars: 20000

    memory:
      provider: local-supermemory
      memory_enabled: false
      user_profile_enabled: false

    tool_output:
      max_bytes: 12000
      max_lines: 2000
      max_line_length: 2000

    approvals:
      deny:
        - "nix-env *"
        - "nix profile *"
        - "*grep */nix/store*"
        - "*rg */nix/store*"
        - "*find /nix/store*"
        - "*fd */nix/store*"
        - "sudo mount *"

    platforms:
      telegram:
        enabled: true
        home_channel:
          platform: telegram
          chat_id: '8345264184'
          name: Carlo
          user_id: '8345264184'
  '';
in
{
  environment.systemPackages = [ hermesPkg ];

  nix.registry.nixpkgs.flake = inputs.nixpkgs;

  environment.etc."host-manifest.md".text = ''
    # Pi NixOS Host Manifest (Auto-Generated by NixOS — Do Not Edit)

    - **Host:** ${config.networking.hostName} (Raspberry Pi 4B, aarch64, NixOS ${config.system.stateVersion})
    - **Firewall:** Tailscale-only (`tailscale0` trusted; only TCP 22 open on LAN)
    - **Services & Ports:**
      - `photoprism`: `0.0.0.0:${toString config.services.photoprism.port}` (originals: `${config.services.photoprism.originalsPath}`, storage: `${config.services.photoprism.storagePath}`)
      - `supermemory`: `127.0.0.1:6767` (container: `drive-ai-memory`)
      - `hermes-dashboard`: `0.0.0.0:9119` (tailnet-only + basic auth)
      - `hermes-gateway`: Telegram bot
      - `samba-smbd`: tailnet-only SMB3 share for `/mnt/ssd`
    - **Storage:** `/mnt/ssd` (256 GB NVMe, `nofail`, live PhotoPrism + Supermemory data — never format)
    - **Secrets:** Managed by `sops-nix` -> `/run/secrets/` (`0400`). Never search `/nix/store/` for credentials.
    - **Custody Boundaries:**
      - `pi-nixos` repo, `gh` auth, and `nixos-rebuild` builds live on WSL2/PC, **not** on this Pi.
      - Never run `nix-env` or `nix profile install`. Use `nix run nixpkgs#<pkg> -- <args>` for ephemeral one-off tools.
      - Never mount or touch the legacy Debian 13 SD card.
  '';

  users.groups.hermes = {};
  users.users.hermes = {
    isSystemUser = true;
    group = "hermes";
    home = "/var/lib/hermes";
    createHome = false;
    shell = pkgs.bashInteractive;
    description = "Unprivileged Hermes Agent service user (no sudo)";
  };
  users.users.carlo.extraGroups = [ "hermes" ];

  sops.secrets.hermes_env = {
    owner = "hermes";
    group = "hermes";
    mode = "0600";
    path = "/var/lib/hermes/.env";
  };

  systemd.tmpfiles.rules = [
    "d /var/lib/hermes 0750 hermes hermes -"
    "d /var/lib/hermes/skills-mutable 0750 hermes hermes -"
    "d /var/lib/hermes/state 0750 hermes hermes -"
    "Z /var/lib/hermes - hermes hermes -"
    "L+ /var/lib/hermes/config.yaml - - - - ${hermesConfig}"
    "L+ /var/lib/hermes/SOUL.md - - - - ${hermesSoul}"
    "L+ /var/lib/hermes/skills-core - - - - ${hermesSkillsCore}"
    "L+ /var/lib/hermes/plugins - - - - ${hermesPlugins}"
    "L+ /home/carlo/.hermes - - - - /var/lib/hermes"
  ];

  systemd.services.hermes-skills-mutable-init = {
    description = "Initialize Git-backed /var/lib/hermes/skills-mutable repository";
    wantedBy = [ "multi-user.target" ];
    before = [ "hermes-gateway.service" "hermes-dashboard.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      User = "hermes";
      Group = "hermes";
    };
    script = ''
      set -euo pipefail
      REPO=/var/lib/hermes/skills-mutable
      if [ ! -d "$REPO/.git" ]; then
        ${pkgs.git}/bin/git -C "$REPO" init -b main
        ${pkgs.git}/bin/git -C "$REPO" config user.name "Hermes Pi"
        ${pkgs.git}/bin/git -C "$REPO" config user.email "hermes@pi.local"
        touch "$REPO/.gitkeep"
        ${pkgs.git}/bin/git -C "$REPO" add .gitkeep
        ${pkgs.git}/bin/git -C "$REPO" commit -m "init: Git-backed skills-mutable repository"
      fi
    '';
  };

  systemd.services.hermes-gateway = {
    description = "Hermes Agent Gateway - Messaging Platform Integration";
    after = [ "network-online.target" "hermes-skills-mutable-init.service" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    path = [ hermesNixShims ];
    serviceConfig = {
      Type = "simple";
      User = "hermes";
      Group = "hermes";
      WorkingDirectory = "/var/lib/hermes";
      Environment = [
        "HERMES_HOME=/var/lib/hermes"
        "LM_BASE_URL=http://<TAILSCALE_IP_2>:1234/v1"
        "LM_API_KEY=lm-studio"
        "HERMES_SUPERVISED_CHILD=1"
      ];
      EnvironmentFile = [
        config.sops.secrets.hermes_env.path
        config.sops.templates."supermemory-client.env".path
      ];
      NoNewPrivileges = true;
      ExecStart = "${hermesPkg}/bin/hermes gateway run";
      Restart = "always";
      RestartSec = 5;
      RestartPreventExitStatus = 78;
      KillMode = "mixed";
      TimeoutStopSec = 70;
      StandardOutput = "journal";
      StandardError = "journal";
    };
  };

  systemd.services.hermes-dashboard = {
    description = "Hermes Agent Web Dashboard";
    documentation = [ "https://hermes-agent.nousresearch.com/docs/user-guide/features/web-dashboard" ];
    after = [ "network-online.target" "hermes-skills-mutable-init.service" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    path = [ hermesNixShims ];
    serviceConfig = {
      Type = "simple";
      User = "hermes";
      Group = "hermes";
      WorkingDirectory = "/var/lib/hermes";
      Environment = [
        "HERMES_HOME=/var/lib/hermes"
        "LM_BASE_URL=http://<TAILSCALE_IP_2>:1234/v1"
        "LM_API_KEY=lm-studio"
      ];
      EnvironmentFile = [
        config.sops.secrets.hermes_env.path
        config.sops.templates."supermemory-client.env".path
      ];
      NoNewPrivileges = true;
      ExecStart = "${hermesPkg}/bin/hermes dashboard --host 0.0.0.0 --port 9119 --no-open";
      Restart = "always";
      RestartSec = 10;
      RestartPreventExitStatus = 78;
      StandardOutput = "journal";
      StandardError = "journal";
    };
  };
}
