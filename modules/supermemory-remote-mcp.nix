{ config, lib, pkgs, ... }:

let
  cfg = config.services.supermemoryRemoteMcp;
  mcpCoreDir = pkgs.linkFarm "mcp-http-core" [
    {
      name = "mcp_http_core.py";
      path = ../scripts/mcp_http_core.py;
    }
  ];
in
{
  options.services.supermemoryRemoteMcp = {
    enable = lib.mkEnableOption "remote Supermemory MCP Streamable HTTP bridge over Tailscale Funnel";
  };

  config = lib.mkIf cfg.enable {
    sops.secrets = {
      supermemory_mcp_oauth_client_id = {
        sopsFile = ../secrets/pi.yaml;
        owner = "root";
        group = "root";
        mode = "0400";
      };
      supermemory_mcp_oauth_client_secret = {
        sopsFile = ../secrets/pi.yaml;
        owner = "root";
        group = "root";
        mode = "0400";
      };
    };

    # supermemory_api_key is declared in modules/memory.nix and reused here.
    sops.templates."supermemory-mcp-http.env" = {
      owner = "root";
      group = "root";
      mode = "0400";
      content = ''
        SUPERMEMORY_BASE_URL=http://127.0.0.1:6767
        SUPERMEMORY_CONTAINER_TAG=drive-ai-memory
        SUPERMEMORY_API_KEY=${config.sops.placeholder.supermemory_api_key}
        SUPERMEMORY_MCP_OAUTH_CLIENT_ID=${config.sops.placeholder.supermemory_mcp_oauth_client_id}
        SUPERMEMORY_MCP_OAUTH_CLIENT_SECRET=${config.sops.placeholder.supermemory_mcp_oauth_client_secret}
      '' + lib.optionalString config.services.wslSweRemoteMcp.enable ''
        WSL_SWE_MCP_UPSTREAM_URL=http://127.0.0.1:6769/mcp
        WSL_SWE_MCP_INTERNAL_TOKEN=${config.sops.placeholder.wsl_swe_mcp_oauth_client_secret}
      '';
    };

    systemd.services.supermemory-mcp-http = {
      description = "Supermemory Remote MCP Streamable HTTP bridge (OAuth 2.1, loopback only)";
      after = [ "network-online.target" "supermemory.service" ]
        ++ lib.optionals config.services.wslSweRemoteMcp.enable [ "wsl-swe-mcp-http.service" ];
      wants = [ "network-online.target" "supermemory.service" ]
        ++ lib.optionals config.services.wslSweRemoteMcp.enable [ "wsl-swe-mcp-http.service" ];
      wantedBy = [ "multi-user.target" ];
      unitConfig.OnFailure = [ "watchdog-alert@%n.service" ];
      serviceConfig = {
        Type = "simple";
        DynamicUser = true;
        Environment = [
          "SUPERMEMORY_MCP_HOST=127.0.0.1"
          "SUPERMEMORY_MCP_PORT=6768"
          "PYTHONUNBUFFERED=1"
          "PYTHONPATH=${mcpCoreDir}"
        ];
        EnvironmentFile = config.sops.templates."supermemory-mcp-http.env".path;
        ExecStart = "${pkgs.python3}/bin/python3 ${../scripts/supermemory_mcp_http.py} --host 127.0.0.1 --port 6768";
        Restart = "on-failure";
        RestartSec = 5;
        MemoryHigh = "128M";
        MemoryMax = "256M";
        NoNewPrivileges = true;
        PrivateTmp = true;
        PrivateDevices = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectControlGroups = true;
        ProtectKernelLogs = true;
        ProtectClock = true;
        ProtectHostname = true;
        LockPersonality = true;
        RestrictSUIDSGID = true;
        RestrictNamespaces = true;
        RestrictRealtime = true;
        RestrictAddressFamilies = [ "AF_INET" ];
        CapabilityBoundingSet = "";
        AmbientCapabilities = "";
        SystemCallArchitectures = "native";
        UMask = "0077";
        StandardOutput = "journal";
        StandardError = "journal";
        SyslogIdentifier = "supermemory-mcp-http";
      };
    };
  };
}
