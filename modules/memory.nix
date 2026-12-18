{ config, pkgs, ... }:

let
  aiMemScripts = pkgs.runCommand "ai-mem-scripts" { } ''
    mkdir -p "$out"
    cp ${./ai-mem}/*.py "$out/"
    chmod +x "$out"/*.py
    substituteInPlace "$out/ai_mem_common.py" \
      --replace-fail 'GOG_BIN = str(Path.home() / ".local" / "bin" / "gog")' 'GOG_BIN = "${pkgs.gogcli}/bin/gog"' \
      --replace-fail 'PDFTOTEXT_BIN = "/usr/bin/pdftotext"' 'PDFTOTEXT_BIN = "${pkgs.poppler-utils}/bin/pdftotext"'
    substituteInPlace "$out/ai-mem-backup-drive.py" \
      --replace-fail 'AGE_BIN = "/usr/bin/age"' 'AGE_BIN = "${pkgs.age}/bin/age"'
  '';

  # D-12: Legacy Debian /etc/machine-id needed to unlock existing /mnt/ssd/supermemory/data store.
  smSearch = pkgs.writeShellScriptBin "sm-search" ''
    set -euo pipefail
    for _env in "$HOME/.config/supermemory/client.env" "/var/lib/ai-memory/.config/supermemory/client.env" "${config.sops.templates."supermemory-client.env".path}"; do
      if [ -r "$_env" ]; then
        set -a
        source "$_env"
        set +a
        break
      fi
    done
    exec ${pkgs.python3}/bin/python3 - "$@" << 'PYEOF'
import json, os, sys, urllib.request, urllib.error

base = os.environ.get("SUPERMEMORY_BASE_URL", "http://127.0.0.1:6767").rstrip("/")
key = os.environ.get("SUPERMEMORY_API_KEY", "")
tag = os.environ.get("SUPERMEMORY_CONTAINER_TAG", "drive-ai-memory")
headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

args = sys.argv[1:]
if not args or args[0] in ("-h", "--help"):
    print("Usage: sm-search [--list | --chunks] <query>", file=sys.stderr)
    sys.exit(2)

def post_json(path, payload):
    req = urllib.request.Request(f"{base}{path}", data=json.dumps(payload).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())

mode_note = ""
try:
    if args[0] == "--list":
        data = post_json("/v3/documents/list", {"containerTags": [tag], "limit": 20, "page": 1, "includeContent": False})
        items = data.get("results") or data.get("memories") or []
    elif args[0] == "--chunks":
        query = " ".join(args[1:]).strip()
        if not query:
            print("Usage: sm-search --chunks <query>", file=sys.stderr)
            sys.exit(2)
        data = post_json("/v3/search", {"q": query, "containerTags": [tag], "limit": 8})
        items = data.get("results") or []
        mode_note = " (chunks /v3/search)"
    else:
        query = " ".join(args)
        data = post_json("/v4/search", {"q": query, "containerTag": tag, "limit": 8})
        items = data.get("results") or data.get("memories") or []
        if not items:
            chunk_data = post_json("/v3/search", {"q": query, "containerTags": [tag], "limit": 8})
            items = chunk_data.get("results") or []
            if items:
                mode_note = " (fallback: /v3/search chunks)"
except urllib.error.URLError as e:
    print(f"Supermemory error: {e}", file=sys.stderr)
    sys.exit(1)

print(f"Found {len(items)} item(s) in container '{tag}'{mode_note}:")
for i, item in enumerate(items, 1):
    title = item.get("title") or item.get("customId") or item.get("documentId") or item.get("id") or "(untitled)"
    snippet = item.get("memory") or item.get("chunk") or item.get("summary") or item.get("content") or ""
    if not snippet and isinstance(item.get("chunks"), list) and item["chunks"]:
        first_chunk = item["chunks"][0]
        if isinstance(first_chunk, dict):
            snippet = first_chunk.get("content") or first_chunk.get("text") or ""
    snippet = " ".join(str(snippet).split())[:240]
    print(f"{i}. [{title}] {snippet}")
PYEOF
  '';

  smAdd = pkgs.writeShellScriptBin "sm-add" ''
    set -euo pipefail
    if [ "$#" -lt 2 ]; then
      echo "Usage: sm-add <custom-id> <content...>" >&2
      exit 2
    fi
    for _env in "$HOME/.config/supermemory/client.env" "/var/lib/ai-memory/.config/supermemory/client.env" "${config.sops.templates."supermemory-client.env".path}"; do
      if [ -r "$_env" ]; then
        set -a
        source "$_env"
        set +a
        break
      fi
    done
    exec ${pkgs.python3}/bin/python3 - "$@" << 'PYEOF'
import json, os, sys, urllib.request, urllib.error

base = os.environ.get("SUPERMEMORY_BASE_URL", "http://127.0.0.1:6767").rstrip("/")
key = os.environ.get("SUPERMEMORY_API_KEY", "")
tag = os.environ.get("SUPERMEMORY_CONTAINER_TAG", "drive-ai-memory")
custom_id = sys.argv[1]
content = " ".join(sys.argv[2:])

payload = {"content": content, "customId": custom_id, "containerTag": tag}
headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
req = urllib.request.Request(f"{base}/v3/documents", data=json.dumps(payload).encode(), headers=headers, method="POST")
try:
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode())
        print(f"Saved customId={custom_id} status={data.get('status', 'ok')} id={data.get('id') or 'none'}")
except urllib.error.URLError as e:
    print(f"Supermemory error: {e}", file=sys.stderr)
    sys.exit(1)
PYEOF
  '';
  # D-42 (Issue #6): kernel-level systemd sandboxing shared by all memory.nix
  # services running under the dedicated unprivileged aimem account.
  aimemSandboxBase = {
    ProtectSystem = "strict";
    ProtectHome = true;
    PrivateTmp = true;
    PrivateDevices = true;
    NoNewPrivileges = true;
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
    CapabilityBoundingSet = "";
    AmbientCapabilities = "";
    SystemCallArchitectures = "native";
    UMask = "0027";
  };
in
{
  users.groups.aimem = { };
  users.users.aimem = {
    isSystemUser = true;
    group = "aimem";
    # ADR D-45 (Issue #17): hermes-shared grants read-only access to
    # /var/lib/hermes-shared/resume/facts.yaml; /var/lib/hermes/skills-mutable
    # is scoped via POSIX ACLs in modules/hermes.nix (no broad hermes group).
    extraGroups = [ "hermes-shared" ];
    home = "/var/lib/ai-memory";
    createHome = true;
    description = "Dedicated unprivileged AI-Memory & Supermemory service account";
  };
  users.users.carlo.extraGroups = [ "aimem" ];

  sops.secrets.supermemory_legacy_machine_id = {
    owner = "aimem";
    group = "aimem";
    mode = "0400";
  };

  # D-11: Run the prebuilt arm64 glibc binary on /mnt/ssd/supermemory/bin/ unmodified.
  programs.nix-ld.enable = true;

  environment.systemPackages = with pkgs; [
    gogcli
    poppler-utils
    smSearch
    smAdd
  ];

  sops = {
    secrets = {
      supermemory_openai_base_url = {
        owner = "aimem";
        group = "aimem";
      };
      supermemory_openai_api_key = {
        owner = "aimem";
        group = "aimem";
      };
      supermemory_openai_model = {
        owner = "aimem";
        group = "aimem";
      };
      supermemory_api_key = {
        owner = "aimem";
        group = "aimem";
      };
      gog_keyring_password = {
        owner = "aimem";
        group = "aimem";
        path = "/var/lib/ai-memory/.config/gogcli/keyring_password";
        mode = "0600";
      };
    };

    templates = {
      "supermemory-server.env" = {
        path = "/var/lib/ai-memory/.config/supermemory/server.env";
        owner = "aimem";
        group = "aimem";
        mode = "0600";
        content = ''
          SUPERMEMORY_HOST=127.0.0.1
          SUPERMEMORY_PORT=6767
          PORT=6767
          SUPERMEMORY_DATA_DIR=/mnt/ssd/supermemory/data
          XDG_CACHE_HOME=/mnt/ssd/supermemory/cache
          HF_HOME=/mnt/ssd/supermemory/cache/huggingface
          SUPERMEMORY_EMBEDDING_RAM_LIMIT=256mb
          SUPERMEMORY_INGEST_CONCURRENCY=1
          SUPERMEMORY_DISABLE_TELEMETRY=1
          OPENAI_BASE_URL=${config.sops.placeholder.supermemory_openai_base_url}
          OPENAI_API_KEY=${config.sops.placeholder.supermemory_openai_api_key}
          OPENAI_MODEL=${config.sops.placeholder.supermemory_openai_model}
        '';
      };

      "supermemory-client.env" = {
        path = "/var/lib/ai-memory/.config/supermemory/client.env";
        owner = "aimem";
        group = "aimem";
        mode = "0440";
        content = ''
          SUPERMEMORY_BASE_URL=http://127.0.0.1:6767
          SUPERMEMORY_CONTAINER_TAG=drive-ai-memory
          SUPERMEMORY_API_KEY=${config.sops.placeholder.supermemory_api_key}
        '';
      };

      "supermemory-proxy.env" = {
        owner = "aimem";
        group = "aimem";
        mode = "0400";
        content = ''
          PI_TAILSCALE_IP=${config.sops.placeholder.pi_tailscale_ip}
        '';
      };
    };
  };

  systemd.tmpfiles.rules = [
    "d /var/lib/ai-memory 0750 aimem aimem -"
    "d /var/lib/ai-memory/.config 0750 aimem aimem -"
    "d /var/lib/ai-memory/.config/supermemory 0750 aimem aimem -"
    "d /var/lib/ai-memory/.config/gogcli 0700 aimem aimem -"
    "d /var/lib/ai-memory/.local 0750 aimem aimem -"
    "d /var/lib/ai-memory/.local/ai-memory 0750 aimem aimem -"
    "d /var/lib/ai-memory/resume 0750 aimem aimem -"
  ];

  systemd.services.supermemory = {
    description = "Supermemory local knowledge-graph server (native arm64 on SSD)";
    documentation = [ "https://supermemory.ai/docs/self-hosting/configuration" ];
    after = [ "network-online.target" "mnt-ssd.mount" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" "mnt-ssd.mount" ];
    unitConfig = {
      StartLimitIntervalSec = 300;
      StartLimitBurst = 5;
      OnFailure = [ "watchdog-alert@%n.service" ];
    };
    serviceConfig = aimemSandboxBase // {
      Type = "exec";
      User = "aimem";
      Group = "aimem";
      WorkingDirectory = "/mnt/ssd/supermemory/data";
      EnvironmentFile = config.sops.templates."supermemory-server.env".path;
      ExecStartPre = [
        "${pkgs.util-linux}/bin/mountpoint -q /mnt/ssd"
        "${pkgs.coreutils}/bin/test -x /mnt/ssd/supermemory/bin/supermemory-server"
      ];
      ExecStart = "/mnt/ssd/supermemory/bin/supermemory-server";
      Restart = "on-failure";
      RestartSec = 15;
      TimeoutStopSec = 60;
      MemoryHigh = "1200M";
      MemoryMax = "1600M";
      MemorySwapMax = "1G";
      CPUQuota = "200%";
      Nice = 10;
      LimitCORE = 0;
      IOSchedulingClass = "best-effort";
      IOSchedulingPriority = 7;
      IOAccounting = true;
      IOWriteBandwidthMax = "/mnt/ssd 2M";
      OOMPolicy = "stop";
      ManagedOOMMemoryPressure = "kill";
      ManagedOOMMemoryPressureLimit = "75%";
      StandardOutput = "journal";
      StandardError = "journal";
      SyslogIdentifier = "supermemory";
      ReadWritePaths = [ "/mnt/ssd/supermemory" ];
      BindReadOnlyPaths = [
        "${config.sops.secrets.supermemory_legacy_machine_id.path}:/etc/machine-id"
      ];
    };
  };

  systemd.services.supermemory-tailscale-proxy = {
    description = "Hardened TCP proxy exposing Supermemory (127.0.0.1:6767) on tailscale0:6767";
    after = [ "network-online.target" "tailscaled.service" "supermemory.service" ];
    wants = [ "network-online.target" "tailscaled.service" "supermemory.service" ];
    wantedBy = [ "multi-user.target" ];
    unitConfig.OnFailure = [ "watchdog-alert@%n.service" ];
    serviceConfig = aimemSandboxBase // {
      Type = "simple";
      User = "aimem";
      Group = "aimem";
      EnvironmentFile = config.sops.templates."supermemory-proxy.env".path;
      ExecStart = "${pkgs.socat}/bin/socat TCP-LISTEN:6767,bind=\${PI_TAILSCALE_IP},reuseaddr,fork TCP:127.0.0.1:6767";
      Restart = "on-failure";
      RestartSec = 5;
    };
  };

  systemd.services.ai-mem-ingest = {
    description = "AI-Memory ingest: Drive inbox -> Supermemory";
    after = [ "network-online.target" "supermemory.service" ];
    wants = [ "network-online.target" ];
    unitConfig.OnFailure = [ "watchdog-alert@%n.service" ];
    serviceConfig = aimemSandboxBase // {
      Type = "oneshot";
      User = "aimem";
      Group = "aimem";
      ReadWritePaths = [ "/var/lib/ai-memory" ];
      ExecStart = "${pkgs.python3}/bin/python3 ${aiMemScripts}/ai-mem-ingest.py --now";
      TimeoutStartSec = 900;
    };
  };

  systemd.timers.ai-mem-ingest = {
    description = "Run AI-Memory ingest every 15 minutes";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "2min";
      OnUnitActiveSec = "15min";
      Persistent = true;
      Unit = "ai-mem-ingest.service";
    };
  };

  systemd.services.ai-mem-publish = {
    description = "AI-Memory publish: Supermemory -> Drive published/ (<=8 md)";
    after = [ "network-online.target" "supermemory.service" ];
    wants = [ "network-online.target" ];
    unitConfig.OnFailure = [ "watchdog-alert@%n.service" ];
    serviceConfig = aimemSandboxBase // {
      Type = "oneshot";
      User = "aimem";
      Group = "aimem";
      ReadWritePaths = [ "/var/lib/ai-memory" ];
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
    description = "Supermemory PGlite age-encrypted memory backup to Google Drive";
    after = [ "network-online.target" "mnt-ssd.mount" ];
    wants = [ "network-online.target" ];
    unitConfig.OnFailure = [ "watchdog-alert@%n.service" ];
    serviceConfig = aimemSandboxBase // {
      Type = "oneshot";
      User = "aimem";
      Group = "aimem";
      Environment = [
        "SUPERMEMORY_BACKUP_SOPS_YAML=${../.sops.yaml}"
      ];
      ReadWritePaths = [ "/var/lib/ai-memory" ];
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

  # 6-hourly Git repo mirror to Google Drive (skills-mutable only)
  systemd.services.skills-mutable-drive-sync = {
    description = "Mirror /var/lib/hermes/skills-mutable Markdown snapshot to Google Drive";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    unitConfig.OnFailure = [ "watchdog-alert@%n.service" ];
    path = [ pkgs.git pkgs.coreutils pkgs.python3 ];
    serviceConfig = aimemSandboxBase // {
      Type = "oneshot";
      User = "aimem";
      Group = "aimem";
      Environment = [
        "GIT_CONFIG_COUNT=1"
        "GIT_CONFIG_KEY_0=safe.directory"
        "GIT_CONFIG_VALUE_0=/var/lib/hermes/skills-mutable"
      ];
      ReadWritePaths = [ "/var/lib/ai-memory" ];
      ExecStart = "${pkgs.python3}/bin/python3 ${aiMemScripts}/ai-mem-repo-sync-drive.py --repo skills-mutable --now";
      TimeoutStartSec = 600;
      Nice = 10;
      IOSchedulingClass = "best-effort";
      IOSchedulingPriority = 7;
    };
  };

  systemd.timers.skills-mutable-drive-sync = {
    description = "Run skills-mutable git mirror to Google Drive every 6 hours";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "15min";
      OnUnitActiveSec = "6h";
      AccuracySec = "1min";
      Persistent = true;
      Unit = "skills-mutable-drive-sync.service";
    };
  };

  # Read-only fine-grained GitHub PAT for pi-nixos Drive mirror (isolated from hermes-gateway)
  sops.secrets.pi_nixos_ro_pat = {
    owner = "aimem";
    group = "aimem";
  };

  sops.templates."pi-nixos-drive-sync.env" = {
    owner = "aimem";
    group = "aimem";
    mode = "0400";
    content = ''
      GITHUB_TOKEN=${config.sops.placeholder.pi_nixos_ro_pat}
    '';
  };

  # 6-hourly pi-nixos repo + GitHub metadata mirror to Google Drive
  systemd.services.pi-nixos-drive-sync = {
    description = "Mirror tfwe/pi-nixos Markdown snapshot and GITHUB_STATE.md to Google Drive";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    unitConfig.OnFailure = [ "watchdog-alert@%n.service" ];
    path = [ pkgs.git pkgs.coreutils pkgs.python3 ];
    serviceConfig = aimemSandboxBase // {
      Type = "oneshot";
      User = "aimem";
      Group = "aimem";
      ReadWritePaths = [ "/var/lib/ai-memory" ];
      EnvironmentFile = config.sops.templates."pi-nixos-drive-sync.env".path;
      ExecStart = "${pkgs.python3}/bin/python3 ${aiMemScripts}/ai-mem-repo-sync-drive.py --repo pi-nixos --now";
      TimeoutStartSec = 600;
      Nice = 10;
      IOSchedulingClass = "best-effort";
      IOSchedulingPriority = 7;
    };
  };

  systemd.timers.pi-nixos-drive-sync = {
    description = "Run pi-nixos git & GitHub state mirror to Google Drive every 30 minutes";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "20min";
      OnUnitActiveSec = "30min";
      AccuracySec = "1min";
      Persistent = true;
      Unit = "pi-nixos-drive-sync.service";
    };
  };
}