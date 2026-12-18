{ config, pkgs, adminPubKey, ... }:

{
  boot.loader.grub.enable = false;
  boot.loader.generic-extlinux-compatible.enable = true;

  # ADR D-83 (SD-write wear mitigation): mount /tmp in RAM instead of on the SD card.
  boot.tmp = {
    useTmpfs = true;
    tmpfsSize = "256M";
  };

  boot.kernelParams = [
    # Disable UAS on the Sabrent RTL9210 NVMe bridge (falls back to BOT) to prevent
    # mainline-kernel xhci_hcd queue-depth hangs under heavy write/swap load.
    "usb-storage.quirks=0bda:9210:u"
  ];

  # ADR D-83 (SD-write wear mitigation): suppress atime writes and batch ext4
  # journal commits (default commit=5) to cut SD-card write amplification.
  fileSystems."/" = {
    device = "/dev/disk/by-label/NIXOS_SD";
    fsType = "ext4";
    options = [
      "noatime"
      "commit=60"
    ];
  };

  fileSystems."/mnt/ssd" = {
    device = "/dev/disk/by-uuid/9a250ab5-4cb5-4ecd-bb91-4549b378cf5c";
    fsType = "ext4";
    options = [
      "nofail"
      "noatime"
      "x-systemd.device-timeout=15s"
    ];
  };

  systemd.services.rtl9210-usb-reset = {
    description = "Reset RTL9210 USB-NVMe bridge if present before mounting /mnt/ssd";
    wantedBy = [ "local-fs-pre.target" ];
    before = [ "local-fs-pre.target" "mnt-ssd.mount" ];
    restartIfChanged = false;
    unitConfig = {
      DefaultDependencies = false;
      ConditionPathIsMountPoint = "!/mnt/ssd";
    };
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    script = ''
      if ${pkgs.util-linux}/bin/mountpoint -q /mnt/ssd; then
        echo "Skipping RTL9210 USB reset: /mnt/ssd is already mounted"
        exit 0
      fi
      for dev in /sys/bus/usb/devices/*; do
        if [ -f "$dev/idVendor" ] && [ -f "$dev/idProduct" ]; then
          if [ "$(cat "$dev/idVendor")" = "0bda" ] && [ "$(cat "$dev/idProduct")" = "9210" ]; then
            echo "Resetting RTL9210 USB-NVMe bridge at $dev"
            echo 0 > "$dev/authorized"
            sleep 1
            echo 1 > "$dev/authorized"
            sleep 2
          fi
        fi
      done
    '';
  };

  # ADR D-87: Unattended SSD USB VBUS power-cycle recovery (uhubctl) + hardware watchdog.
  # Coredump suppression stays scoped to supermemory.service (LimitCORE = 0) per ADR D-81.
  systemd.settings.Manager.RuntimeWatchdogSec = "30s";

  systemd.services.ssd-usb-recover = {
    description = "Auto-recover /mnt/ssd via uhubctl USB VBUS power-cycle if NVMe drops";
    restartIfChanged = false;
    unitConfig.OnFailure = [ "watchdog-alert@%n.service" ];
    serviceConfig = {
      Type = "oneshot";
      TimeoutStartSec = 180;
    };
    script = ''
      set -euo pipefail
      DEV="/dev/disk/by-uuid/9a250ab5-4cb5-4ecd-bb91-4549b378cf5c"

      if ${pkgs.util-linux}/bin/mountpoint -q /mnt/ssd; then
        exit 0
      fi

      echo "ssd-usb-recover: /mnt/ssd is not mounted; stopping SSD services"
      ${pkgs.systemd}/bin/systemctl stop supermemory.service photoprism.service samba-smbd.service || true

      if [ ! -b "$DEV" ]; then
        hubs="$(${pkgs.uhubctl}/bin/uhubctl 2>/dev/null || true)"
        case "$hubs" in
          *"2109:3431"*) ;;
          *)
            echo "ssd-usb-recover: expected Pi 4B VIA hub 2109:3431 not found; skipping uhubctl" >&2
            exit 1
            ;;
        esac
        echo "ssd-usb-recover: $DEV absent; power-cycling Pi 4B VIA 2109:3431 USB hubs via uhubctl"
        ${pkgs.uhubctl}/bin/uhubctl -l 2 -a off || true
        ${pkgs.uhubctl}/bin/uhubctl -l 1-1 -a off || true
        ${pkgs.coreutils}/bin/sleep 3
        ${pkgs.uhubctl}/bin/uhubctl -l 2 -a on || true
        ${pkgs.uhubctl}/bin/uhubctl -l 1-1 -a on || true

        for _ in $(${pkgs.coreutils}/bin/seq 1 20); do
          [ -b "$DEV" ] && break
          ${pkgs.coreutils}/bin/sleep 1
        done
      fi

      if [ ! -b "$DEV" ]; then
        echo "ssd-usb-recover: $DEV did not re-enumerate after USB power-cycle" >&2
        exit 1
      fi

      echo "ssd-usb-recover: running non-destructive e2fsck -p on $DEV"
      rc=0
      ${pkgs.e2fsprogs}/bin/e2fsck -p "$DEV" || rc=$?
      if [ "$rc" -ge 2 ]; then
        echo "ssd-usb-recover: e2fsck returned $rc (needs manual check); aborting mount" >&2
        exit "$rc"
      fi

      echo "ssd-usb-recover: mounting /mnt/ssd and restarting SSD services"
      ${pkgs.systemd}/bin/systemctl start mnt-ssd.mount supermemory.service photoprism.service samba-smbd.service
    '';
  };

  systemd.timers.ssd-usb-recover = {
    description = "Check /mnt/ssd every 15 minutes and auto-recover via uhubctl if dropped";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "10min";
      OnUnitActiveSec = "15min";
      Unit = "ssd-usb-recover.service";
    };
  };

  # Migrated from Debian 13 /etc/udev/rules.d/99-usb-storage-no-autosuspend.rules:
  # keep the Pi 4 VIA VL805 hub and Sabrent RTL9210 enclosure from autosuspending.
  services.udev.extraRules = ''
    ACTION=="add|change", SUBSYSTEM=="usb", ATTR{idVendor}=="2109", ATTR{idProduct}=="3431", TEST=="power/control", ATTR{power/control}="on"
    ACTION=="add|change", SUBSYSTEM=="usb", ATTR{idVendor}=="0bda", ATTR{idProduct}=="9210", TEST=="power/control", ATTR{power/control}="on"
  '';

  networking = {
    hostName = "pi";
    useDHCP = true;
    firewall = {
      enable = true;
      allowedTCPPorts = [ 22 ];
      allowedUDPPorts = [ config.services.tailscale.port ];
      # ADR D-43 (Issue #7): explicit per-port allowlist on tailscale0 instead of
      # blanket interface trust (enforced with --netfilter-mode=nodivert below).
      interfaces.tailscale0 = {
        allowedTCPPorts = [
          445  # Samba SMB3 (tailnet-only; D-10 POINTOPOINT TUN quirk)
          2342 # PhotoPrism
          8081 # llm-arbiter (Pi WoL gateway + cloud failover)
          8770 # jobsearch-serve
          8900 # govee-lights
          9119 # hermes-dashboard
          9130 # digest-board
        ];
      };
    };
  };

  users.users.carlo = {
    isNormalUser = true;
    extraGroups = [ "wheel" ];
    openssh.authorizedKeys.keys = [ adminPubKey ];
  };
  security.sudo.wheelNeedsPassword = false;

  services.openssh = {
    enable = true;
    settings = {
      PasswordAuthentication = false;
      KbdInteractiveAuthentication = false;
      PermitRootLogin = "no";
    };
    hostKeys = [
      {
        path = "/etc/ssh/ssh_host_ed25519_key";
        type = "ed25519";
      }
    ];
  };

  zramSwap = {
    enable = true;
    algorithm = "zstd";
    memoryPercent = 50;
  };

  systemd.oomd = {
    enable = true;
    enableSystemSlice = true;
  };

  # ADR D-83 (SD-write wear mitigation): volatile journald storage so log
  # writes hit RAM, not the SD card; capped runtime size with compression and
  # rate limiting to bound both write volume and runaway log spam.
  # (services.journald.extraConfig was removed upstream in favor of
  # services.journald.settings.Journal, rendered into /etc/systemd/journald.conf.)
  services.journald.settings.Journal = {
    Storage = "volatile";
    RuntimeMaxUse = "64M";
    RuntimeMaxFileSize = "8M";
    Compress = "yes";
    RateLimitIntervalSec = "30s";
    RateLimitBurst = "1000";
  };

  sops = {
    defaultSopsFile = ../../secrets/pi.yaml;
    age.sshKeyPaths = [ "/etc/ssh/ssh_host_ed25519_key" ];
    secrets = {
      tailscale_auth_key = { };
      smb_password = { };
    };
  };

  services.tailscale = {
    enable = true;
    authKeyFile = config.sops.secrets.tailscale_auth_key.path;
    # ADR D-43 (Issue #7): stop tailscaled from inserting `-A ts-input -i tailscale0 -j ACCEPT`
    # ahead of nixos-fw so networking.firewall.interfaces.tailscale0.allowedTCPPorts is enforced.
    extraSetFlags = [ "--netfilter-mode=nodivert" ];
  };

  services.samba = {
    enable = true;
    openFirewall = false;
    nmbd.enable = false;
    winbindd.enable = false;
    settings = {
      global = {
        "workgroup" = "WORKGROUP";
        "server string" = "pi";
        "netbios name" = "pi";
        "security" = "user";
        "hosts allow" = "100.64.0.0/10 127.0.0.1";
        "hosts deny" = "ALL";
        "guest account" = "nobody";
        "map to guest" = "never";
        "server min protocol" = "SMB3";
        "smb encrypt" = "desired";
        "disable netbios" = "yes";
        "smb ports" = "445";
      };
      ssd = {
        "path" = "/mnt/ssd";
        "browseable" = "yes";
        "read only" = "no";
        "guest ok" = "no";
        "valid users" = "carlo";
        "create mask" = "0644";
        "directory mask" = "0755";
        "force user" = "carlo";
      };
    };
  };

  systemd.services.samba-set-password = {
    description = "Sync Samba password for carlo from sops-nix secret";
    wantedBy = [ "multi-user.target" ];
    before = [ "samba-smbd.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    script = ''
      PASS="$(cat ${config.sops.secrets.smb_password.path})"
      printf '%s\n%s\n' "$PASS" "$PASS" | ${pkgs.samba}/bin/smbpasswd -s -a carlo
    '';
  };

  systemd.services.samba-smbd = {
    after = [ "tailscaled.service" "network-online.target" "mnt-ssd.mount" ];
    wants = [ "tailscaled.service" "network-online.target" ];
    partOf = [ "mnt-ssd.mount" ];
    wantedBy = [ "mnt-ssd.mount" ];
    serviceConfig = {
      ExecStartPre = [ "${pkgs.util-linux}/bin/mountpoint -q /mnt/ssd" ];
      Restart = "on-failure";
      RestartSec = "5s";
    };
  };

  nix = {
    settings = {
      experimental-features = [ "nix-command" "flakes" ];
      auto-optimise-store = true;
      trusted-users = [ "root" "@wheel" ];
    };
    gc = {
      automatic = true;
      dates = "weekly";
      options = "--delete-older-than 14d";
    };
  };

  hardware.bluetooth.enable = true;

  environment.systemPackages = with pkgs; [ vim git htop usbutils ];
  system.stateVersion = "26.11";
}
