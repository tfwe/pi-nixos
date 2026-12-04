{ config, pkgs, inputs, ... }:

let
  hermesPkg = inputs.hermes-agent.packages.${pkgs.stdenv.hostPlatform.system}.default;

  hermesSoul = ./hermes/SOUL.md;
  hermesSkillsCore = ../skills-core;
  hermesPlugins = ./hermes/plugins;

  hermesConfig = pkgs.writeText "hermes-config.yaml" ''
    plugins:
      enabled:
        - advanced-delegation
        - dispatch-envelope-gate
        - context-breaker
      disabled: []
      entries: {}
      auto_apply: false
      isolation: in_process

    model:
      default: upstage/solar-mini4:free
      provider: nous
      base_url: https://inference-api.nousresearch.com/v1
      api_mode: chat_completions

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

    tool_output:
      max_bytes: 12000
      max_lines: 2000
      max_line_length: 2000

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

  sops.secrets.hermes_env = {
    owner = "carlo";
    group = "users";
    mode = "0600";
    path = "/var/lib/hermes/.env";
  };

  systemd.tmpfiles.rules = [
    "d /var/lib/hermes 0750 carlo users -"
    "d /var/lib/hermes/skills-mutable 0750 carlo users -"
    "d /var/lib/hermes/state 0750 carlo users -"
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
      User = "carlo";
      Group = "users";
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
    serviceConfig = {
      Type = "simple";
      User = "carlo";
      Group = "users";
      WorkingDirectory = "/var/lib/hermes";
      Environment = [
        "HERMES_HOME=/var/lib/hermes"
        "HERMES_SUPERVISED_CHILD=1"
      ];
      EnvironmentFile = [ config.sops.secrets.hermes_env.path ];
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
    serviceConfig = {
      Type = "simple";
      User = "carlo";
      Group = "users";
      WorkingDirectory = "/var/lib/hermes";
      Environment = [
        "HERMES_HOME=/var/lib/hermes"
      ];
      EnvironmentFile = [ config.sops.secrets.hermes_env.path ];
      ExecStart = "${hermesPkg}/bin/hermes dashboard --host 0.0.0.0 --port 9119 --no-open";
      Restart = "always";
      RestartSec = 10;
      RestartPreventExitStatus = 78;
      StandardOutput = "journal";
      StandardError = "journal";
    };
  };
}
