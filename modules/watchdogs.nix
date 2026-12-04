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
in
{
  environment.systemPackages = [ spendBreaker ];

  systemd.services.antigravity-cli-daemon = {
    description = "Antigravity CLI daemon (coding lanes and outbound correspondence only)";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      Type = "simple";
      User = "carlo";
      Group = "users";
      WorkingDirectory = "/home/carlo";
      Environment = [
        "AGY_SCOPE=coding-lanes,outbound-correspondence"
      ];
      ExecStartPre = "${pkgs.coreutils}/bin/test -x /home/carlo/.local/bin/agy";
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
}
