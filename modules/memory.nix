{ config, pkgs, ... }:

let
  aiMemScripts = pkgs.runCommand "ai-mem-scripts" { } ''
    mkdir -p "$out"
    cp ${./ai-mem}/*.py "$out/"
    chmod +x "$out"/*.py
    substituteInPlace "$out/ai_mem_common.py" \
      --replace-fail 'GOG_BIN = "/home/carlo/.local/bin/gog"' 'GOG_BIN = "${pkgs.gogcli}/bin/gog"' \
      --replace-fail 'PDFTOTEXT_BIN = "/usr/bin/pdftotext"' 'PDFTOTEXT_BIN = "${pkgs.poppler-utils}/bin/pdftotext"'
  '';

  # D-12: Legacy Debian /etc/machine-id needed to unlock existing /mnt/ssd/supermemory/data store.
  legacyMachineId = pkgs.writeText "supermemory-legacy-machine-id" "<LEGACY_MACHINE_ID>\n";
in
{
  # D-11: Run the prebuilt arm64 glibc binary on /mnt/ssd/supermemory/bin/ unmodified.
  programs.nix-ld.enable = true;

  environment.systemPackages = with pkgs; [
    gogcli
    poppler-utils
  ];

  sops = {
    secrets = {
      supermemory_openai_base_url = {
        owner = "carlo";
      };
      supermemory_openai_api_key = {
        owner = "carlo";
      };
      supermemory_openai_model = {
        owner = "carlo";
      };
      supermemory_api_key = {
        owner = "carlo";
      };
      gog_keyring_password = {
        owner = "carlo";
        path = "/home/carlo/.config/gogcli/keyring_password";
        mode = "0600";
      };
    };

    templates = {
      "supermemory-server.env" = {
        path = "/home/carlo/.config/supermemory/server.env";
        owner = "carlo";
        mode = "0600";
        content = ''
          SUPERMEMORY_HOST=127.0.0.1
          SUPERMEMORY_PORT=6767
          PORT=6767
          SUPERMEMORY_DATA_DIR=/mnt/ssd/supermemory/data
          XDG_CACHE_HOME=/mnt/ssd/supermemory/cache
          HF_HOME=/mnt/ssd/supermemory/cache/huggingface
          SUPERMEMORY_EMBEDDING_RAM_LIMIT=256mb
          SUPERMEMORY_DISABLE_TELEMETRY=1
          OPENAI_BASE_URL=${config.sops.placeholder.supermemory_openai_base_url}
          OPENAI_API_KEY=${config.sops.placeholder.supermemory_openai_api_key}
          OPENAI_MODEL=${config.sops.placeholder.supermemory_openai_model}
        '';
      };

      "supermemory-client.env" = {
        path = "/home/carlo/.config/supermemory/client.env";
        owner = "carlo";
        mode = "0600";
        content = ''
          SUPERMEMORY_BASE_URL=http://127.0.0.1:6767
          SUPERMEMORY_CONTAINER_TAG=drive-ai-memory
          SUPERMEMORY_API_KEY=${config.sops.placeholder.supermemory_api_key}
        '';
      };
    };
  };

  systemd.tmpfiles.rules = [
    "d /home/carlo/.config/supermemory 0700 carlo users -"
    "d /home/carlo/.config/gogcli 0700 carlo users -"
    "d /home/carlo/.local/ai-memory 0755 carlo users -"
  ];

  systemd.services.supermemory = {
    description = "Supermemory local knowledge-graph server (native arm64 on SSD)";
    documentation = [ "https://supermemory.ai/docs/self-hosting/configuration" ];
    after = [ "network-online.target" "mnt-ssd.mount" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    unitConfig = {
      StartLimitIntervalSec = 300;
      StartLimitBurst = 5;
    };
    serviceConfig = {
      Type = "exec";
      User = "carlo";
      Group = "users";
      WorkingDirectory = "/mnt/ssd/supermemory/data";
      EnvironmentFile = config.sops.templates."supermemory-server.env".path;
      ExecStartPre = [
        "${pkgs.util-linux}/bin/mountpoint -q /mnt/ssd"
        "${pkgs.coreutils}/bin/test -x /mnt/ssd/supermemory/bin/supermemory-server"
      ];
      ExecStart = "/mnt/ssd/supermemory/bin/supermemory-server";
      Restart = "on-failure";
      RestartSec = 15;
      TimeoutStopSec = 30;
      MemoryHigh = "1200M";
      MemoryMax = "1600M";
      MemorySwapMax = "1G";
      CPUQuota = "200%";
      Nice = 10;
      OOMPolicy = "stop";
      StandardOutput = "journal";
      StandardError = "journal";
      SyslogIdentifier = "supermemory";
      NoNewPrivileges = true;
      PrivateTmp = true;
      BindReadOnlyPaths = [
        "${legacyMachineId}:/etc/machine-id"
      ];
    };
  };

  systemd.services.ai-mem-ingest = {
    description = "AI-Memory ingest: Drive inbox -> Supermemory";
    after = [ "network-online.target" "supermemory.service" ];
    wants = [ "network-online.target" ];
    serviceConfig = {
      Type = "oneshot";
      User = "carlo";
      Group = "users";
      ExecStart = "${pkgs.python3}/bin/python3 ${aiMemScripts}/ai-mem-ingest.py --now";
      TimeoutStartSec = 900;
    };
  };

  systemd.timers.ai-mem-ingest = {
    description = "Run AI-Memory ingest every 5 minutes";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "2min";
      OnUnitActiveSec = "5min";
      Persistent = true;
      Unit = "ai-mem-ingest.service";
    };
  };

  systemd.services.ai-mem-publish = {
    description = "AI-Memory publish: Supermemory -> Drive published/ (<=8 md)";
    after = [ "network-online.target" "supermemory.service" ];
    wants = [ "network-online.target" ];
    serviceConfig = {
      Type = "oneshot";
      User = "carlo";
      Group = "users";
      ExecStart = "${pkgs.python3}/bin/python3 ${aiMemScripts}/ai-mem-publish.py --now";
      TimeoutStartSec = 900;
    };
  };

  systemd.timers.ai-mem-publish = {
    description = "Run AI-Memory publish every 1 hour (fallback catch-up)";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "10min";
      OnUnitActiveSec = "1h";
      Persistent = true;
      Unit = "ai-mem-publish.service";
    };
  };

  systemd.services.supermemory-backup = {
    description = "Supermemory PGlite encrypted memory backup to Google Drive";
    after = [ "network-online.target" "mnt-ssd.mount" ];
    wants = [ "network-online.target" ];
    serviceConfig = {
      Type = "oneshot";
      User = "carlo";
      Group = "users";
      ExecStart = "${pkgs.python3}/bin/python3 ${aiMemScripts}/ai-mem-backup-drive.py --now";
      TimeoutStartSec = 600;
      Nice = 10;
      IOSchedulingClass = "best-effort";
      IOSchedulingPriority = 7;
    };
  };

  systemd.timers.supermemory-backup = {
    description = "Run Supermemory PGlite backup to Google Drive every 6 hours";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "15min";
      OnUnitActiveSec = "6h";
      AccuracySec = "1min";
      Persistent = true;
      Unit = "supermemory-backup.service";
    };
  };
}
