{ config, pkgs, adminPubKey, ... }:

{
  boot.loader.grub.enable = false;
  boot.loader.generic-extlinux-compatible.enable = true;

  fileSystems."/" = {
    device = "/dev/disk/by-label/NIXOS_SD";
    fsType = "ext4";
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
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    script = ''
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

  networking = {
    hostName = "pi";
    useDHCP = true;
    firewall = {
      enable = true;
      trustedInterfaces = [ "tailscale0" ];
      allowedTCPPorts = [ 22 ];
      allowedUDPPorts = [ config.services.tailscale.port ];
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

  sops = {
    defaultSopsFile = ../../secrets/pi.yaml;
    age.sshKeyPaths = [ "/etc/ssh/ssh_host_ed25519_key" ];
    secrets.tailscale_auth_key = { };
  };

  services.tailscale = {
    enable = true;
    authKeyFile = config.sops.secrets.tailscale_auth_key.path;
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

  environment.systemPackages = with pkgs; [ vim git htop usbutils ];
  system.stateVersion = "26.11";
}
