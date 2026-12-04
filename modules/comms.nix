{ config, pkgs, ... }:

{
  systemd.tmpfiles.rules = [
    "d /mnt/ssd/photoprism-storage 0777 root root -"
  ];

  systemd.services.whatsapp-spike-listener = {
    description = "Structurally read-only WhatsApp spike listener (armReadOnlyGuard)";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    unitConfig.ConditionPathExists = "/home/carlo/comms/whatsapp-spike-listener.py";
    serviceConfig = {
      Type = "simple";
      User = "carlo";
      Group = "users";
      WorkingDirectory = "/home/carlo/comms";
      Environment = [
        "WHATSAPP_READ_ONLY=1"
        "ARM_READ_ONLY_GUARD=1"
      ];
      ExecStart = "${pkgs.python3}/bin/python3 /home/carlo/comms/whatsapp-spike-listener.py";
      Restart = "on-failure";
      RestartSec = 15;
      StandardOutput = "journal";
      StandardError = "journal";
    };
  };

  systemd.services.digest-board = {
    description = "Daily action digest board (draft-only Gmail + read-only WhatsApp)";
    after = [ "network-online.target" "supermemory.service" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    unitConfig.ConditionPathExists = "/home/carlo/comms/digest-board.py";
    serviceConfig = {
      Type = "simple";
      User = "carlo";
      Group = "users";
      WorkingDirectory = "/home/carlo/comms";
      Environment = [
        "GMAIL_MODE=draft-only"
        "WHATSAPP_READ_ONLY=1"
      ];
      ExecStart = "${pkgs.python3}/bin/python3 /home/carlo/comms/digest-board.py";
      Restart = "on-failure";
      RestartSec = 15;
      StandardOutput = "journal";
      StandardError = "journal";
    };
  };

  systemd.services.jobsearch-serve = {
    description = "Portfolio & job search local service backed by facts.yaml";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    unitConfig.ConditionPathExists = "/home/carlo/jobsearch/serve.py";
    serviceConfig = {
      Type = "simple";
      User = "carlo";
      Group = "users";
      WorkingDirectory = "/home/carlo/jobsearch";
      Environment = [
        "RESUME_FACTS_PATH=/home/carlo/resume/facts.yaml"
      ];
      ExecStart = "${pkgs.python3}/bin/python3 /home/carlo/jobsearch/serve.py";
      Restart = "on-failure";
      RestartSec = 15;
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
      ExecStart = "${pkgs.python3}/bin/python3 /home/carlo/resume/sync_drive.py";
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
}
