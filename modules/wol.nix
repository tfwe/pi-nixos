{ config, pkgs, ... }:

let
  wakePc = pkgs.writeShellApplication {
    name = "wake-pc";
    runtimeInputs = with pkgs; [ wakeonlan coreutils ];
    text = ''
      set -euo pipefail

      ENV_FILE="${config.sops.templates."wake-pc.env".path}"
      if [[ ! -r "$ENV_FILE" ]]; then
        echo "ERROR: Cannot read $ENV_FILE (check sops-nix secret permissions)." >&2
        exit 1
      fi

      # shellcheck disable=SC1090
      source "$ENV_FILE"

      is_awake() {
        # shellcheck disable=SC2016
        timeout 2 bash -c 'exec 3<>"/dev/tcp/$1/$2"' _ "$PC_TAILSCALE_IP" "$PC_SSH_PORT" 2>/dev/null
      }

      if [[ "''${1:-}" == "--status" ]]; then
        if is_awake; then
          echo "PC is awake (SSH reachable)."
          exit 0
        fi
        echo "PC is offline (SSH unreachable)."
        exit 1
      fi

      if is_awake; then
        echo "PC is already awake (SSH reachable)."
        exit 0
      fi

      echo "Sending Wake-on-LAN magic packet..."
      wakeonlan -i "$PC_BROADCAST" "$PC_MAC"
      wakeonlan "$PC_MAC" >/dev/null 2>&1 || true

      if [[ "''${1:-}" == "--no-wait" ]]; then
        exit 0
      fi

      echo "Waiting up to 90s for PC WSL2 SSH..."
      for i in $(seq 1 45); do
        if is_awake; then
          echo "PC is awake and reachable after $((i * 2))s."
          exit 0
        fi
        sleep 2
      done

      echo "Timed out waiting for PC WSL2 SSH. Check if Windows booted or Tailscale is up." >&2
      exit 1
    '';
  };
in
{
  sops.secrets.pc_mac = { };
  sops.secrets.pc_broadcast = { };
  sops.secrets.pc_tailscale_ip = { };
  sops.secrets.pc_ssh_port = { };

  sops.templates."wake-pc.env" = {
    owner = "carlo";
    group = "hermes";
    mode = "0440";
    content = ''
      PC_MAC=${config.sops.placeholder.pc_mac}
      PC_BROADCAST=${config.sops.placeholder.pc_broadcast}
      PC_TAILSCALE_IP=${config.sops.placeholder.pc_tailscale_ip}
      PC_SSH_PORT=${config.sops.placeholder.pc_ssh_port}
    '';
  };

  environment.systemPackages = [
    pkgs.wakeonlan
    wakePc
  ];
}
