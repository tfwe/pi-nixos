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

  watchdogAlert = pkgs.writeShellScriptBin "watchdog-alert" ''
    set -euo pipefail

    FAILED_UNIT="''${1:-unknown.service}"
    CHAT_ID="$(${pkgs.coreutils}/bin/tr -d '[:space:]' < ${config.sops.secrets.telegram_chat_id.path})"

    if [ -z "''${TELEGRAM_BOT_TOKEN:-}" ] || [ -z "$CHAT_ID" ]; then
      echo "watchdog-alert: missing TELEGRAM_BOT_TOKEN or telegram_chat_id; skipping Telegram notify for $FAILED_UNIT" >&2
      exit 0
    fi

    HOST="$(${pkgs.coreutils}/bin/uname -n 2>/dev/null || echo pi)"
    LOGS="$(${pkgs.systemd}/bin/journalctl -u "$FAILED_UNIT" -n 12 --no-pager --output=short-iso 2>/dev/null | ${pkgs.coreutils}/bin/tail -c 2500 || true)"
    MSG="[watchdog-alert] $HOST: $FAILED_UNIT failed

$LOGS"

    ${pkgs.curl}/bin/curl -fsS --max-time 15       -X POST "https://api.telegram.org/bot''${TELEGRAM_BOT_TOKEN}/sendMessage"       --data-urlencode "chat_id=''${CHAT_ID}"       --data-urlencode "text=''${MSG}" >/dev/null
  '';
in
{
  environment.systemPackages = [ spendBreaker evalHermesTraces ];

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
    };
    script = ''
      set -euo pipefail
      FAILED=0

      if ! ${pkgs.util-linux}/bin/mountpoint -q /mnt/ssd; then
        echo "WATCHDOG FAIL: /mnt/ssd is not mounted" >&2
        FAILED=1
      fi

      for unit in supermemory samba-smbd hermes-gateway hermes-dashboard photoprism; do
        if ! ${pkgs.systemd}/bin/systemctl is-active --quiet "$unit"; then
          echo "WATCHDOG FAIL: $unit is not active" >&2
          FAILED=1
        fi
      done

      check_if_staged() {
        local path="$1" unit="$2"
        if [ -e "$path" ] && ! ${pkgs.systemd}/bin/systemctl is-active --quiet "$unit"; then
          echo "WATCHDOG FAIL: $unit is not active" >&2
          FAILED=1
        fi
      }

      check_if_staged /var/lib/comms/whatsapp-spike/listen.mjs whatsapp-spike-listener
      check_if_staged /var/lib/comms/digest-board/server.py digest-board
      check_if_staged /var/lib/jobsearch/jobsearch/jobsearch/serve.py jobsearch-serve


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

      exit "$FAILED"
    '';
  };

  systemd.services."watchdog-alert@" = {
    description = "Zero-token Telegram failure alert for %i";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    serviceConfig = {
      Type = "oneshot";
      EnvironmentFile = [ config.sops.secrets.hermes_env.path ];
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
}
