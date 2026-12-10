{ config, ... }:

{
  sops.secrets = {
    govee_left_ip = { };
    govee_left_ble = { };
    govee_right_ip = { };
    govee_right_ble = { };
    govee_latitude = { };
    govee_longitude = { };
    govee_timezone = { };
  };

  sops.templates."govee-lights.env" = {
    owner = "govee";
    group = "govee";
    mode = "0400";
    content = ''
      GOVEE_BIND_HOST=${config.sops.placeholder.pi_tailscale_ip}
      GOVEE_PUBLIC_URL=http://${config.sops.placeholder.pi_tailscale_ip}:8900
      GOVEE_LATITUDE=${config.sops.placeholder.govee_latitude}
      GOVEE_LONGITUDE=${config.sops.placeholder.govee_longitude}
      GOVEE_TIMEZONE=${config.sops.placeholder.govee_timezone}
    '';
  };

  sops.templates."govee-devices.json" = {
    owner = "govee";
    group = "govee";
    mode = "0400";
    content = ''
      {
        "left": {
          "ip": "${config.sops.placeholder.govee_left_ip}",
          "ble": "${config.sops.placeholder.govee_left_ble}"
        },
        "right": {
          "ip": "${config.sops.placeholder.govee_right_ip}",
          "ble": "${config.sops.placeholder.govee_right_ble}"
        }
      }
    '';
  };

  services.govee-lights = {
    enable = true;
    port = 8900;
    environmentFile = config.sops.templates."govee-lights.env".path;
    devicesFile = config.sops.templates."govee-devices.json".path;
    schedules.enable = true;
  };
}
