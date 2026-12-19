{ config, lib, pkgs, ... }:

let
  cfg = config.services.wslSweRemoteMcp;
  mcpCoreDir = pkgs.linkFarm "wsl-swe-mcp-http-core" [
    {
      name = "mcp_http_core.py";
      path = ../scripts/mcp_http_core.py;
    }
  ];
in
{
  options.services.wslSweRemoteMcp = {
    enable = lib.mkEnableOption "remote WSL2 SWE MCP Streamable HTTP bridge over Tailscale Funnel";
  };

  config = lib.mkIf cfg.enable {
    sops.secrets = {
      wsl_swe_mcp_oauth_client_id = {
        sopsFile = ../secrets/pi.yaml;
        owner = "root";
        group = "root";
        mode = "0400";
      };
      wsl_swe_mcp_oauth_client_secret = {
        sopsFile = ../secrets/pi.yaml;
        owner = "root";
        group = "root";
        mode = "0400";
      };
    };

    sops.templates."wsl-swe-mcp-http.env" = {
      owner = "root";
      group = "root";
      mode = "0400";
      content = ''
        WSL_SWE_MCP_OAUTH_CLIENT_ID=${config.sops.placeholder.wsl_swe_mcp_oauth_client_id}
        WSL_SWE_MCP_OAUTH_CLIENT_SECRET=${config.sops.placeholder.wsl_swe_mcp_oauth_client_secret}
        WSL_SWE_MCP_INTERNAL_TOKEN=${config.sops.placeholder.wsl_swe_mcp_oauth_client_secret}
      '';
    };

    systemd.services.wsl-swe-mcp-http = {
      description = "WSL2 SWE Remote MCP Streamable HTTP bridge (OAuth 2.1, loopback only)";
      after = [ "network-online.target" "tailscaled.service" ];
      wants = [ "network-online.target" ];
      wantedBy = [ "multi-user.target" ];
      unitConfig.OnFailure = [ "watchdog-alert@%n.service" ];
      serviceConfig = {
        Type = "simple";
        User = "hermes";
        Group = "hermes";
        Environment = [
          "WSL_SWE_MCP_HOST=127.0.0.1"
          "WSL_SWE_MCP_PORT=6769"
          "WSL_SWE_MCP_WSL_RUN=/run/current-system/sw/bin/wsl-run"
          "PYTHONPATH=${mcpCoreDir}"
          "PYTHONUNBUFFERED=1"
        ];
        EnvironmentFile = config.sops.templates."wsl-swe-mcp-http.env".path;
        ExecStart = "${pkgs.python3}/bin/python3 ${../scripts/wsl_swe_mcp_http.py} --host 127.0.0.1 --port 6769";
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
        RestrictAddressFamilies = [ "AF_INET" "AF_INET6" ];
        CapabilityBoundingSet = "";
        AmbientCapabilities = "";
        SystemCallArchitectures = "native";
        UMask = "0077";
        StandardOutput = "journal";
        StandardError = "journal";
        SyslogIdentifier = "wsl-swe-mcp-http";
      };
    };
  };
}
