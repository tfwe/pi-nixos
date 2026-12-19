# Drive wear monitor (Issue #91).
#
# Nightly SMART/NVMe wear probe plus eMMC write-rate accounting. A oneshot
# service triggered by a daily timer at 04:30; threshold breaches exit
# non-zero so systemd routes the failure to watchdog-alert@. Per-device
# state and per-day history live under /mnt/ssd (NVMe-backed SSD).
{ config, lib, pkgs, ... }:

let
  cfg = config.services.drive-wear-monitor;
in
{
  options.services.drive-wear-monitor = {
    enable = lib.mkEnableOption "the drive wear monitor nightly SMART/eMMC wear probe (Issue #91)";

    smartctlDevice = lib.mkOption {
      type = lib.types.str;
      default = "/dev/sda";
      description = "Block device passed to smartctl for the wear probe.";
    };

    smartctlSat = lib.mkOption {
      type = lib.types.str;
      default = "sntrealtek";
      description = "SAT transport hint forwarded to smartctl; empty disables it.";
    };

    percentageUsedMax = lib.mkOption {
      type = lib.types.int;
      default = 80;
      description = "Alert threshold for NVMe Percentage Used.";
    };

    temperatureMaxC = lib.mkOption {
      type = lib.types.int;
      default = 70;
      description = "Alert threshold for drive temperature in degrees Celsius.";
    };

    mmcWriteGbPerDayMax = lib.mkOption {
      type = lib.types.number;
      default = 2.0;
      description = "Alert threshold for eMMC writes in GB per day.";
    };

    stateDir = lib.mkOption {
      type = lib.types.str;
      default = "/mnt/ssd/state/drive-wear-monitor";
      description = "State directory for per-device wear snapshots.";
    };

    historyFile = lib.mkOption {
      type = lib.types.str;
      default = "${cfg.stateDir}/history.jsonl";
      description = "JSONL history file (one compact record per day).";
    };
  };

  config = lib.mkIf cfg.enable {
    environment.systemPackages = [ pkgs.smartmontools ];

    systemd.services.drive-wear-monitor = {
      description = "Drive wear monitor nightly SMART/eMMC probe (Issue #91)";
      wantedBy = [ ];
      after = [ ];
      before = [ ];
      unitConfig.OnFailure = [ "watchdog-alert@%n.service" ];
      serviceConfig = {
        Type = "oneshot";
        Environment = [
          "DRIVE_WEAR_SMARTCTL=${pkgs.smartmontools}/bin/smartctl"
          "DRIVE_WEAR_DEVICE=${cfg.smartctlDevice}"
          "DRIVE_WEAR_SAT=${cfg.smartctlSat}"
          "DRIVE_WEAR_PCT_MAX=${toString cfg.percentageUsedMax}"
          "DRIVE_WEAR_TEMP_MAX=${toString cfg.temperatureMaxC}"
          "DRIVE_WEAR_MMC_GB_MAX=${toString cfg.mmcWriteGbPerDayMax}"
          "DRIVE_WEAR_STATE_DIR=${cfg.stateDir}"
          "DRIVE_WEAR_HISTORY=${cfg.historyFile}"
        ];
        ExecStart = "${pkgs.python3}/bin/python ${../pkgs/drive-wear-monitor.py}";
        StateDirectory = "drive-wear-monitor";
        RuntimeDirectory = "drive-wear-monitor";
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        PrivateDevices = false;
        ProtectKernelTunables = true;
        ProtectControlGroups = true;
        NoNewPrivileges = true;
        ReadWritePaths = [ "/mnt/ssd" ];
        BindReadOnlyPaths = [ cfg.smartctlDevice "/sys/fs/ext4" ];
        UMask = "0077";
        Nice = 10;
        IOSchedulingClass = "best-effort";
      };
    };

    systemd.timers.drive-wear-monitor = {
      description = "Daily drive wear monitor probe at 04:30 (Issue #91)";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "*-*-* 04:30:00";
        Persistent = true;
        RandomizedDelaySec = "10min";
        Unit = "drive-wear-monitor.service";
      };
    };

    meta.maintainers = [
      {
        name = "tfw_e";
        github = "tfwe";
      }
    ];
  };
}