{ config, pkgs, ... }:

let
  commsPython = pkgs.python3.withPackages (ps: [
    ps.pyyaml
    ps.requests
    ps.google-api-python-client
    ps.google-auth
    ps.google-auth-oauthlib
    ps.google-auth-httplib2
  ]);
in
{
  environment.systemPackages = with pkgs; [
    nodejs
    tectonic
    commsPython
  ];

  systemd.tmpfiles.rules = [
    "d /mnt/ssd/photoprism-storage 0777 root root -"
    "d /var/lib/hermes/scripts 0750 carlo users -"
    "d /var/lib/hermes/skills/productivity 0750 carlo users -"
  ];

  sops.secrets.pi_tailscale_ip = { };

  sops.templates."digest-board.env" = {
    owner = "carlo";
    group = "users";
    mode = "0400";
    content = ''
      DIGEST_BOARD_HOST=${config.sops.placeholder.pi_tailscale_ip}
    '';
  };

  systemd.services.whatsapp-spike-listener = {
    description = "Structurally read-only WhatsApp spike listener (armReadOnlyGuard)";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    unitConfig.ConditionPathExists = "/home/carlo/comms/whatsapp-spike/listen.mjs";
    serviceConfig = {
      Type = "simple";
      User = "carlo";
      Group = "users";
      WorkingDirectory = "/home/carlo/comms/whatsapp-spike";
      Environment = [
        "WHATSAPP_READ_ONLY=1"
        "ARM_READ_ONLY_GUARD=1"
        "PATH=/run/current-system/sw/bin:/home/carlo/.local/bin:/home/carlo/bin"
      ];
      ExecStart = "${pkgs.nodejs}/bin/node /home/carlo/comms/whatsapp-spike/listen.mjs";
      Restart = "on-failure";
      RestartSec = 15;
      StandardOutput = "journal";
      StandardError = "journal";
    };
  };

  systemd.services.digest-board = {
    description = "Daily action digest board (draft-only Gmail + read-only WhatsApp)";
    after = [ "network-online.target" "tailscaled.service" "supermemory.service" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    unitConfig.ConditionPathExists = "/home/carlo/comms/digest-board/server.py";
    serviceConfig = {
      Type = "simple";
      User = "carlo";
      Group = "users";
      WorkingDirectory = "/home/carlo/comms/digest-board";
      EnvironmentFile = [
        config.sops.templates."digest-board.env".path
      ];
      Environment = [
        "GMAIL_MODE=draft-only"
        "WHATSAPP_READ_ONLY=1"
        "WHATSAPP_SPIKE=/home/carlo/comms/whatsapp-spike"
        "HERMES_HOME=/var/lib/hermes"
        "PATH=/run/current-system/sw/bin:/home/carlo/.local/bin:/home/carlo/bin"
      ];
      ExecStart = "${commsPython}/bin/python3 /home/carlo/comms/digest-board/server.py";
      Restart = "on-failure";
      RestartSec = 15;
      StandardOutput = "journal";
      StandardError = "journal";
    };
  };

  systemd.services.jobsearch-serve = {
    description = "Portfolio & job search local service backed by facts.yaml";
    after = [ "network-online.target" "tailscaled.service" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    unitConfig.ConditionPathExists = "/home/carlo/jobsearch/jobsearch/serve.py";
    serviceConfig = {
      Type = "simple";
      User = "carlo";
      Group = "users";
      WorkingDirectory = "/home/carlo/jobsearch";
      EnvironmentFile = [ "-/home/carlo/.config/jobsearch/serve.env" ];
      Environment = [
        "RESUME_FACTS_PATH=/home/carlo/resume/facts.yaml"
        "PYTHONPATH=/home/carlo/jobsearch"
        "TECTONIC_BIN=${pkgs.tectonic}/bin/tectonic"
        "PATH=/run/current-system/sw/bin:/home/carlo/.local/bin:/home/carlo/bin"
      ];
      ExecStart = "${commsPython}/bin/python3 -m jobsearch.serve --host 0.0.0.0 --port 8770";
      Restart = "on-failure";
      RestartSec = 10;
      RestartPreventExitStatus = 78;
      StandardOutput = "journal";
      StandardError = "journal";
    };
  };

  services.photoprism = {
    enable = true;
    address = "0.0.0.0";
    port = 2342;
    originalsPath = "/mnt/ssd/photos";
    storagePath = "/mnt/ssd/photoprism-storage";
    settings = {
      PHOTOPRISM_ADMIN_USER = "carlo";
      PHOTOPRISM_PUBLIC = "false";
      PHOTOPRISM_WORKERS = "1";
      PHOTOPRISM_DISABLE_TENSORFLOW = "true";
      PHOTOPRISM_INDEX_SCHEDULE = "@every 15m";
    };
  };

  systemd.services.photoprism = {
    after = [ "mnt-ssd.mount" "network-online.target" ];
    wants = [ "network-online.target" ];
    serviceConfig.ExecStartPre = [
      "${pkgs.util-linux}/bin/mountpoint -q /mnt/ssd"
    ];
  };

  systemd.services.resume-drive-sync = {
    description = "Sync /home/carlo/resume/facts.yaml to Google Drive";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    unitConfig.ConditionPathExists = "/home/carlo/resume/sync_drive.py";
    serviceConfig = {
      Type = "oneshot";
      User = "carlo";
      Group = "users";
      ExecStart = "${commsPython}/bin/python3 /home/carlo/resume/sync_drive.py";
    };
  };

  systemd.timers.resume-drive-sync = {
    description = "Sync resume facts to Google Drive every 6 hours";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "10min";
      OnUnitActiveSec = "6h";
      Persistent = true;
      Unit = "resume-drive-sync.service";
    };
  };

  systemd.services.hermes-shared-sync = {
    description = "Sync approved read-only carlo assets into /var/lib/hermes-shared for hermes";
    wantedBy = [ "multi-user.target" ];
    before = [ "hermes-gateway.service" "hermes-dashboard.service" ];
    serviceConfig = {
      Type = "oneshot";
      User = "carlo";
      Group = "hermes";
      UMask = "0027";
    };
    script = ''
      set -euo pipefail
      if [ -r /home/carlo/resume/facts.yaml ]; then
        ${pkgs.coreutils}/bin/install -m 0440 /home/carlo/resume/facts.yaml /var/lib/hermes-shared/resume/.facts.yaml.tmp
        ${pkgs.coreutils}/bin/mv -f /var/lib/hermes-shared/resume/.facts.yaml.tmp /var/lib/hermes-shared/resume/facts.yaml
      fi
      if [ -r /home/carlo/bin/agy-run ]; then
        ${pkgs.coreutils}/bin/install -m 0550 /home/carlo/bin/agy-run /var/lib/hermes-shared/bin/.agy-run.tmp
        ${pkgs.coreutils}/bin/mv -f /var/lib/hermes-shared/bin/.agy-run.tmp /var/lib/hermes-shared/bin/agy-run
      fi
    '';
  };

  systemd.paths.hermes-shared-sync = {
    description = "Watch approved carlo assets for /var/lib/hermes-shared sync";
    wantedBy = [ "multi-user.target" ];
    pathConfig.PathChanged = [
      "/home/carlo/resume/facts.yaml"
      "/home/carlo/bin/agy-run"
    ];
  };
}
