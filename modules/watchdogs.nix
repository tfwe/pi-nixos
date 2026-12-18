{ config, pkgs, ... }:

let
  spendBreaker = pkgs.writeShellScriptBin "api-spend-breaker" ''
    set -euo pipefail
    export WARN_USD=7
    export HARD_USD=10
    export SPEND_BREAKER_MODE_NAME="free-only-openrouter"
    exec ${pkgs.python3}/bin/python3 ${./watchdogs/api-spend-breaker.py} "$@"
  '';

  evalHermesTraces = pkgs.writeShellScriptBin "eval-hermes-traces" ''
    set -euo pipefail
    exec ${pkgs.python3}/bin/python3 ${../scripts/eval-hermes-traces.py} "$@"
  '';

  stagedCoderWatcher = pkgs.writeShellScriptBin "staged-coder-watcher" ''
    set -euo pipefail
    exec ${pkgs.python3}/bin/python3 ${./watchdogs/staged-coder-watcher.py} "$@"
  '';

  watchdogAlert = pkgs.writeShellScriptBin "watchdog-alert" ''
    set -euo pipefail

    FAILED_UNIT="''${1:-unknown.service}"
    CHAT_ID=""
    if [ -n "''${CREDENTIALS_DIRECTORY:-}" ] && [ -r "''${CREDENTIALS_DIRECTORY:-}/telegram_chat_id" ]; then
      CHAT_ID="$(${pkgs.coreutils}/bin/tr -d '[:space:]' < "''${CREDENTIALS_DIRECTORY:-}/telegram_chat_id")"
    elif [ -r "${config.sops.secrets.telegram_chat_id.path}" ]; then
      CHAT_ID="$(${pkgs.coreutils}/bin/tr -d '[:space:]' < "${config.sops.secrets.telegram_chat_id.path}")"
    fi

    if [ -z "''${TELEGRAM_BOT_TOKEN:-}" ] || [ -z "$CHAT_ID" ]; then
      echo "watchdog-alert: missing TELEGRAM_BOT_TOKEN or telegram_chat_id; cannot notify Telegram for $FAILED_UNIT" >&2
      ${pkgs.util-linux}/bin/wall "watchdog-alert: $FAILED_UNIT failed (Telegram credentials missing)" 2>/dev/null || true
      exit 1
    fi

    HOST="$(${pkgs.coreutils}/bin/uname -n 2>/dev/null || echo pi)"
    LOGS="$(${pkgs.systemd}/bin/journalctl -u "$FAILED_UNIT" -n 12 --no-pager --output=short-iso 2>/dev/null | ${pkgs.coreutils}/bin/tail -c 2500 || true)"
    MSG="[watchdog-alert] $HOST: $FAILED_UNIT failed

$LOGS"

    printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$TELEGRAM_BOT_TOKEN" | ${pkgs.curl}/bin/curl -fsS --max-time 15 --config - -X POST --data-urlencode "chat_id=''${CHAT_ID}" --data-urlencode "text=''${MSG}" >/dev/null
  '';
in
{
  environment.systemPackages = [ spendBreaker evalHermesTraces stagedCoderWatcher ];

  systemd.tmpfiles.rules = [
    "d /var/lib/hermes/state/eval-scorecards 0750 hermes hermes 30d"
  ];

  systemd.services.antigravity-cli-daemon = {
    enable = false; # agy is an on-demand CLI (via ~/bin/agy-run), not a daemon
    description = "Antigravity CLI daemon (coding lanes and outbound correspondence only)";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    unitConfig.ConditionPathExists = "/home/carlo/.local/bin/agy";
    serviceConfig = {
      Type = "simple";
      User = "carlo";
      Group = "users";
      WorkingDirectory = "/home/carlo";
      Environment = [
        "AGY_SCOPE=coding-lanes,outbound-correspondence"
      ];
      ExecStart = "/home/carlo/.local/bin/agy daemon";
      Restart = "on-failure";
      RestartSec = 10;
      StandardOutput = "journal";
      StandardError = "journal";
    };
  };

  systemd.services.api-spend-breaker = {
    description = "Check monthly API spend against $7 warn / $10 hard circuit breaker";
    after = [ "network-online.target" "local-fs.target" ];
    wants = [ "network-online.target" ];
    unitConfig.OnFailure = [ "watchdog-alert@%n.service" ];
    serviceConfig = {
      Type = "oneshot";
      User = "hermes";
      Group = "hermes";
      UMask = "0027";
      NoNewPrivileges = true;
      EnvironmentFile = [ config.sops.secrets.hermes_env.path ];
      LoadCredential = [
        "telegram_chat_id:${config.sops.secrets.telegram_chat_id.path}"
        "supermemory_openai_api_key:${config.sops.secrets.supermemory_openai_api_key.path}"
      ];
      ExecStart = "${spendBreaker}/bin/api-spend-breaker --quiet";
    };
  };

  systemd.timers.api-spend-breaker = {
    description = "Hourly API spend circuit breaker check";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "5min";
      OnUnitActiveSec = "1h";
      Persistent = true;
      Unit = "api-spend-breaker.service";
    };
  };

  systemd.services.hermes-watchdog = {
    description = "Persistence Law zero-token health watchdog across Pi services and /mnt/ssd";
    after = [ "multi-user.target" ];
    unitConfig.OnFailure = [ "watchdog-alert@%n.service" ];
    serviceConfig = {
      Type = "oneshot";
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
    };
    script = ''
      set -euo pipefail
      FAILED=0

      if ! ${pkgs.util-linux}/bin/mountpoint -q /mnt/ssd; then
        echo "WATCHDOG FAIL: /mnt/ssd is not mounted" >&2
        FAILED=1
      fi

      for unit in supermemory supermemory-tailscale-proxy samba-smbd hermes-gateway hermes-dashboard photoprism digest-board jobsearch-serve govee-lights llm-arbiter; do
        if ! ${pkgs.systemd}/bin/systemctl is-active --quiet "$unit"; then
          echo "WATCHDOG FAIL: $unit is not active" >&2
          FAILED=1
        fi
      done

      if ! ${pkgs.curl}/bin/curl -fsS -m 5 -o /dev/null http://127.0.0.1:6767/; then
        echo "WATCHDOG FAIL: supermemory HTTP liveness check failed on 127.0.0.1:6767" >&2
        FAILED=1
      fi

      check_if_staged() {
        local path="$1" unit="$2"
        if [ -e "$path" ] && ! ${pkgs.systemd}/bin/systemctl is-active --quiet "$unit"; then
          echo "WATCHDOG FAIL: $unit is not active" >&2
          FAILED=1
        fi
      }

      check_if_staged /var/lib/comms/whatsapp-spike/listen.mjs whatsapp-spike-listener

      # Drive repo mirror freshness checks (zero-token)
      check_drive_sync_freshness() {
        local manifest="$1" name="$2" max_age_hours="$3"
        if [ ! -f "$manifest" ]; then
          echo "WATCHDOG FAIL: $name manifest missing at $manifest" >&2
          FAILED=1
          return
        fi
        local created_at
        created_at=$(${pkgs.jq}/bin/jq -r '.created_at // empty' "$manifest" 2>/dev/null)
        if [ -z "$created_at" ]; then
          echo "WATCHDOG FAIL: $name manifest missing created_at field" >&2
          FAILED=1
          return
        fi
        local created_epoch now_epoch age_hours
        created_epoch=$(${pkgs.coreutils}/bin/date -d "$created_at" +%s 2>/dev/null) || created_epoch=0
        now_epoch=$(${pkgs.coreutils}/bin/date +%s)
        age_hours=$(( (now_epoch - created_epoch) / 3600 ))
        if [ "$age_hours" -gt "$max_age_hours" ]; then
          echo "WATCHDOG FAIL: $name last sync $age_hours hours ago (max $max_age_hours)" >&2
          FAILED=1
        fi
      }

      check_drive_sync_freshness "/var/lib/ai-memory/.local/ai-memory/.state/skills-mutable-manifest.json" "skills-mutable-drive-sync" 8
      check_drive_sync_freshness "/var/lib/ai-memory/.local/ai-memory/.state/pi-nixos-mirror-manifest.json" "pi-nixos-drive-sync" 2

      # HTTP health probes (4xx = healthy/auth-gated; 000 or >=500 = fail)
      check_http_health() {
        local name="$1" url="$2" code
        code=$(${pkgs.curl}/bin/curl -sS -o /dev/null -w '%{http_code}' --max-time 5 "$url" 2>/dev/null) || code="000"
        if [ "$code" = "000" ] || [ "$code" -ge 500 ]; then
          echo "WATCHDOG FAIL: $name HTTP probe $url returned $code" >&2
          FAILED=1
        fi
      }

      # supermemory (http://127.0.0.1:6767/) is probed strictly via curl -fsS above

      PI_TAILSCALE_IP=""
      if [ -r "${config.sops.secrets.pi_tailscale_ip.path}" ]; then
        PI_TAILSCALE_IP="$(${pkgs.coreutils}/bin/tr -d '[:space:]' < "${config.sops.secrets.pi_tailscale_ip.path}")"
      fi
      if [ -n "$PI_TAILSCALE_IP" ]; then
        check_http_health "hermes-dashboard" "http://''${PI_TAILSCALE_IP}:9119/"
        check_http_health "photoprism" "http://''${PI_TAILSCALE_IP}:2342/"
        check_http_health "digest-board" "http://''${PI_TAILSCALE_IP}:9130/"
        check_http_health "jobsearch-serve" "http://''${PI_TAILSCALE_IP}:8770/"
        check_http_health "govee-lights" "http://''${PI_TAILSCALE_IP}:8900/"
        check_http_health "llm-arbiter" "http://''${PI_TAILSCALE_IP}:8081/health"
        check_http_health "supermemory-tailscale-proxy" "http://''${PI_TAILSCALE_IP}:6767/"
      else
        echo "WATCHDOG FAIL: pi_tailscale_ip secret unreadable; cannot probe tailnet HTTP services" >&2
        FAILED=1
      fi

      # Recurring timer liveness (2x interval + margin; skip missing units)
      check_timer_liveness() {
        local timer="$1.timer" svc="$1.service" max_age_sec="$2" load_state last_trig active_enter ref_ts ref_epoch now_epoch age_sec svc_result svc_active svc_start
        load_state=$(${pkgs.systemd}/bin/systemctl show "$timer" -p LoadState --value 2>/dev/null || true)
        if [ "$load_state" != "loaded" ]; then
          return 0
        fi
        last_trig=$(${pkgs.systemd}/bin/systemctl show "$timer" -p LastTriggerUSec --value 2>/dev/null || true)
        active_enter=$(${pkgs.systemd}/bin/systemctl show "$timer" -p ActiveEnterTimestamp --value 2>/dev/null || true)
        ref_ts="$last_trig"
        if [ -z "$ref_ts" ] || [ "$ref_ts" = "n/a" ]; then
          ref_ts="$active_enter"
        fi
        if [ -z "$ref_ts" ] || [ "$ref_ts" = "n/a" ]; then
          echo "WATCHDOG FAIL: $timer has no LastTriggerUSec or ActiveEnterTimestamp" >&2
          FAILED=1
          return
        fi
        ref_epoch=$(${pkgs.coreutils}/bin/date -d "$ref_ts" +%s 2>/dev/null) || ref_epoch=0
        now_epoch=$(${pkgs.coreutils}/bin/date +%s)
        age_sec=$(( now_epoch - ref_epoch ))
        if [ "$age_sec" -gt "$max_age_sec" ]; then
          echo "WATCHDOG FAIL: $timer last triggered ''${age_sec}s ago (max ''${max_age_sec}s)" >&2
          FAILED=1
        fi
        svc_result=$(${pkgs.systemd}/bin/systemctl show "$svc" -p Result --value 2>/dev/null || true)
        svc_active=$(${pkgs.systemd}/bin/systemctl show "$svc" -p ActiveState --value 2>/dev/null || true)
        svc_start=$(${pkgs.systemd}/bin/systemctl show "$svc" -p ExecMainStartTimestamp --value 2>/dev/null || true)
        if [ -n "$svc_start" ] && [ "$svc_start" != "n/a" ] && [ "$svc_active" != "active" ] && [ "$svc_active" != "activating" ] && [ -n "$svc_result" ] && [ "$svc_result" != "success" ]; then
          echo "WATCHDOG FAIL: $svc last Result=$svc_result" >&2
          FAILED=1
        fi
      }

      check_timer_liveness "ai-mem-ingest" 2400
      check_timer_liveness "pi-nixos-drive-sync" 4200
      check_timer_liveness "ai-mem-publish" 7800
      check_timer_liveness "api-spend-breaker" 7800
      check_timer_liveness "resume-drive-sync" 45000
      check_timer_liveness "supermemory-backup" 45000
      check_timer_liveness "hermes-state-snapshot" 45000
      check_timer_liveness "skills-mutable-drive-sync" 45000
      check_timer_liveness "hermes-trace-eval" 176400
      check_timer_liveness "staged-coder-watcher" 600

      # Disk headroom (fail if >90% used)
      check_disk_headroom() {
        local mp="$1" pct
        pct=$(${pkgs.coreutils}/bin/df -P "$mp" 2>/dev/null | { read -r _; read -r _ _ _ _ p _; echo "''${p%\%}"; })
        if [ -z "$pct" ] || ! [[ "$pct" =~ ^[0-9]+$ ]]; then
          echo "WATCHDOG FAIL: unable to read disk usage for $mp" >&2
          FAILED=1
          return
        fi
        if [ "$pct" -gt 90 ]; then
          echo "WATCHDOG FAIL: $mp disk usage at ''${pct}% (max 90%)" >&2
          FAILED=1
        fi
      }

      check_disk_headroom "/"
      check_disk_headroom "/mnt/ssd"

      exit "$FAILED"
    '';
  };

  systemd.services."watchdog-alert@" = {
    description = "Zero-token Telegram failure alert for %i";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    serviceConfig = {
      Type = "oneshot";
      User = "hermes";
      Group = "hermes";
      UMask = "0027";
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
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
      EnvironmentFile = [ config.sops.secrets.hermes_env.path ];
      LoadCredential = [
        "telegram_chat_id:${config.sops.secrets.telegram_chat_id.path}"
      ];
      ExecStart = "${watchdogAlert}/bin/watchdog-alert %i";
    };
  };

  systemd.timers.hermes-watchdog = {
    description = "Run Persistence Law watchdog every 6 hours";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "5min";
      OnUnitActiveSec = "6h";
      Persistent = true;
      Unit = "hermes-watchdog.service";
    };
  };

  systemd.services.hermes-state-snapshot = {
    description = "Lint, archive stale skills (>30d), and auto-commit /var/lib/hermes/skills-mutable";
    after = [ "hermes-skills-mutable-init.service" ];
    unitConfig.OnFailure = [ "watchdog-alert@%n.service" ];
    path = [ pkgs.git pkgs.coreutils pkgs.python3 ];
    serviceConfig = {
      Type = "oneshot";
      User = "hermes";
      Group = "hermes";
      UMask = "0027";
      NoNewPrivileges = true;
      ExecStart = "${pkgs.python3}/bin/python3 ${./watchdogs/hermes-state-snapshot.py} --repo /var/lib/hermes/skills-mutable";
    };
  };

  systemd.timers.hermes-state-snapshot = {
    description = "Snapshot Git-backed skills-mutable repository every 6 hours";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "15min";
      OnUnitActiveSec = "6h";
      Persistent = true;
      Unit = "hermes-state-snapshot.service";
    };
  };

  systemd.paths.hermes-state-snapshot = {
    description = "Watch /var/lib/hermes/skills-mutable for changes to trigger immediate lint and snapshot";
    after = [ "hermes-skills-mutable-init.service" ];
    wantedBy = [ "multi-user.target" ];
    pathConfig = {
      PathChanged = "/var/lib/hermes/skills-mutable";
      Unit = "hermes-state-snapshot.service";
      TriggerLimitIntervalSec = "30s";
      TriggerLimitBurst = 3;
    };
  };

  systemd.services.hermes-trace-eval = {
    description = "Zero-token daily Hermes Layer 4 trace grader and scorecard writer";
    after = [ "local-fs.target" "hermes-gateway.service" ];
    unitConfig.OnFailure = [ "watchdog-alert@%n.service" ];
    serviceConfig = {
      Type = "oneshot";
      User = "hermes";
      Group = "hermes";
      UMask = "0027";
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      ReadWritePaths = [ "/var/lib/hermes" ];
      ExecStart = "${evalHermesTraces}/bin/eval-hermes-traces --log-dir /var/lib/hermes/logs --state-db /var/lib/hermes/state.db --since-hours 24 --require-traces --strict --trend-days 7 --fail-on-regression --output-dir /var/lib/hermes/state/eval-scorecards";
    };
  };

  systemd.timers.hermes-trace-eval = {
    description = "Run daily zero-token Hermes trace evaluation";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "daily";
      RandomizedDelaySec = "10min";
      Persistent = true;
      Unit = "hermes-trace-eval.service";
    };
  };

  systemd.services.staged-coder-watcher = {
    description = "Zero-token Layer 1 staged-coder completion watcher";
    after = [ "network-online.target" "tailscaled.service" ];
    wants = [ "network-online.target" ];
    unitConfig.OnFailure = [ "watchdog-alert@%n.service" ];
    serviceConfig = {
      Type = "oneshot";
      User = "hermes";
      Group = "hermes";
      UMask = "0027";
      TimeoutStartSec = "90s";
      MemoryMax = "64M";
      CPUQuota = "20%";
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      PrivateDevices = true;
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
      EnvironmentFile = [ config.sops.secrets.hermes_env.path ];
      LoadCredential = [ "telegram_chat_id:${config.sops.secrets.telegram_chat_id.path}" ];
      ReadWritePaths = [ "/var/lib/hermes/state" ];
      ExecStart = "${stagedCoderWatcher}/bin/staged-coder-watcher --wsl-run /run/current-system/sw/bin/wsl-run";
    };
  };

  systemd.timers.staged-coder-watcher = {
    description = "Poll WSL2 staged-coder status every 2 minutes";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "2min";
      OnUnitActiveSec = "2min";
      RandomizedDelaySec = "10s";
      Persistent = false;
      Unit = "staged-coder-watcher.service";
    };
  };
}
