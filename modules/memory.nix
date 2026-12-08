{ config, pkgs, ... }:

let
  aiMemScripts = pkgs.runCommand "ai-mem-scripts" { } ''
    mkdir -p "$out"
    cp ${./ai-mem}/*.py "$out/"
    chmod +x "$out"/*.py
    substituteInPlace "$out/ai_mem_common.py" \
      --replace-fail 'GOG_BIN = str(Path.home() / ".local" / "bin" / "gog")' 'GOG_BIN = "${pkgs.gogcli}/bin/gog"' \
      --replace-fail 'PDFTOTEXT_BIN = "/usr/bin/pdftotext"' 'PDFTOTEXT_BIN = "${pkgs.poppler-utils}/bin/pdftotext"'
  '';

  # D-12: Legacy Debian /etc/machine-id needed to unlock existing /mnt/ssd/supermemory/data store.
  smSearch = pkgs.writeShellScriptBin "sm-search" ''
    set -euo pipefail
    if [ -f "$HOME/.config/supermemory/client.env" ]; then
      set -a
      source "$HOME/.config/supermemory/client.env"
      set +a
    fi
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
    if [ -f "$HOME/.config/supermemory/client.env" ]; then
      set -a
      source "$HOME/.config/supermemory/client.env"
      set +a
    fi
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
in
{
  sops.secrets.supermemory_legacy_machine_id = {
    owner = "carlo";
    group = "users";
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
      TimeoutStopSec = 60;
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
        "${config.sops.secrets.supermemory_legacy_machine_id.path}:/etc/machine-id"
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

  # 6-hourly Git repo mirror to Google Drive (skills-mutable only)
  systemd.services.skills-mutable-drive-sync = {
    description = "Mirror /var/lib/hermes/skills-mutable Markdown snapshot to Google Drive";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    path = [ pkgs.git pkgs.coreutils pkgs.python3 ];
    serviceConfig = {
      Type = "oneshot";
      User = "carlo";
      Group = "users";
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
    owner = "carlo";
  };

  sops.templates."pi-nixos-drive-sync.env" = {
    owner = "carlo";
    content = ''
      GITHUB_TOKEN=${config.sops.placeholder.pi_nixos_ro_pat}
    '';
  };

  # 6-hourly pi-nixos repo + GitHub metadata mirror to Google Drive
  systemd.services.pi-nixos-drive-sync = {
    description = "Mirror tfwe/pi-nixos Markdown snapshot and GITHUB_STATE.md to Google Drive";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    path = [ pkgs.git pkgs.coreutils pkgs.python3 ];
    serviceConfig = {
      Type = "oneshot";
      User = "carlo";
      Group = "users";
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