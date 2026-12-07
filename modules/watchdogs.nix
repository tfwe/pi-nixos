{ config, pkgs, ... }:

let
  spendBreaker = pkgs.writeShellScriptBin "api-spend-breaker" ''
    set -euo pipefail

    WARN_USD=7
    HARD_USD=10
    STATE_DIR="/var/lib/hermes/state"
    SPEND_FILE="$STATE_DIR/monthly-spend-usd.txt"
    MODE_FILE="$STATE_DIR/spend-breaker-mode"

    DRY_RUN=0
    QUIET=0
    SPEND=""

    while [ "$#" -gt 0 ]; do
      case "$1" in
        --dry-run-spend)
          DRY_RUN=1
          SPEND="''${2:?--dry-run-spend requires a numeric USD value}"
          shift 2
          ;;
        --quiet)
          QUIET=1
          shift
          ;;
        *)
          echo "Usage: api-spend-breaker [--dry-run-spend <usd>] [--quiet]" >&2
          exit 2
          ;;
      esac
    done

    if [ -z "$SPEND" ]; then
      if [ -f "$SPEND_FILE" ]; then
        SPEND="$(tr -d '[:space:]' < "$SPEND_FILE")"
      else
        SPEND="0"
      fi
    fi

    if ${pkgs.gawk}/bin/awk -v s="$SPEND" -v h="$HARD_USD" 'BEGIN { exit !(s + 0 >= h) }'; then
      if [ "$DRY_RUN" -eq 0 ]; then
        mkdir -p "$STATE_DIR"
        printf 'free-only-openrouter\n' > "$MODE_FILE"
      fi
      echo "HARD_BREAKER_TRIPPED (\$$SPEND >= \$$HARD_USD): falling back to free-only-openrouter routes:"
      echo "  - google/gemma-4-31b-it:free"
      echo "  - particle-ai/particle-1:free"
      echo "  - nvidia/nemotron-3-ultra-550b-a55b:free"
      exit 0
    fi

    if ${pkgs.gawk}/bin/awk -v s="$SPEND" -v w="$WARN_USD" 'BEGIN { exit !(s + 0 >= w) }'; then
      if [ "$DRY_RUN" -eq 0 ] && [ -f "$MODE_FILE" ]; then
        rm -f "$MODE_FILE"
      fi
      echo "WARN_THRESHOLD_REACHED (\$$SPEND >= \$$WARN_USD/mo; hard breaker at \$$HARD_USD/mo)"
      exit 0
    fi

    if [ "$DRY_RUN" -eq 0 ] && [ -f "$MODE_FILE" ]; then
      rm -f "$MODE_FILE"
    fi

    if [ "$QUIET" -eq 0 ]; then
      echo "OK (\$$SPEND < \$$WARN_USD/mo)"
    fi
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
  environment.systemPackages = [ spendBreaker ];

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
    after = [ "local-fs.target" ];
    serviceConfig = {
      Type = "oneshot";
      User = "carlo";
      Group = "users";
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

      check_if_staged /home/carlo/comms/whatsapp-spike/listen.mjs whatsapp-spike-listener
      check_if_staged /home/carlo/comms/digest-board/server.py digest-board
      check_if_staged /home/carlo/jobsearch/jobsearch/serve.py jobsearch-serve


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

      check_drive_sync_freshness "/home/carlo/.local/ai-memory/.state/skills-mutable-manifest.json" "skills-mutable-drive-sync" 8
      check_drive_sync_freshness "/home/carlo/.local/ai-memory/.state/pi-nixos-mirror-manifest.json" "pi-nixos-drive-sync" 8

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
    description = "Auto-commit dirty /var/lib/hermes/skills-mutable changes with timestamp";
    after = [ "hermes-skills-mutable-init.service" ];
    serviceConfig = {
      Type = "oneshot";
      User = "carlo";
      Group = "users";
    };
    script = ''
      set -euo pipefail
      REPO=/var/lib/hermes/skills-mutable
      if [ -d "$REPO/.git" ] && [ -n "$(${pkgs.git}/bin/git -C "$REPO" status --porcelain)" ]; then
        ${pkgs.git}/bin/git -C "$REPO" add -A
        ${pkgs.git}/bin/git -C "$REPO" commit -m "snapshot: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
      fi
    '';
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
}
