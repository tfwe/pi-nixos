{ config, lib, pkgs, ... }:

let
  workloads = config.piComms.workloads;

  commsPython = pkgs.python3.withPackages (ps: [
    ps.pyyaml
    ps.requests
    ps.google-api-python-client
    ps.google-auth
    ps.google-auth-oauthlib
    ps.google-auth-httplib2
  ]);

  mkWorkloadOption = { description, entrypoint, workingDirectory ? null, readWritePaths }: {
    enable = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Enable the ${description} service.";
    };
    entrypoint = lib.mkOption {
      type = lib.types.str;
      default = entrypoint;
      description = "Executable script path (imperative /var/lib path or Nix store path) mounted read-only inside the service namespace.";
    };
    workingDirectory = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = workingDirectory;
      description = "Working directory for ${description}.";
    };
    readWritePaths = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = readWritePaths;
      description = "Explicit writable state directories for ${description}.";
    };
  };

  # D-34 / D-42 / D-49 (Issues #81, #6, #10): kernel-level systemd sandboxing
  # shared by all comms.nix services, isolated onto dedicated unprivileged system
  # users (comms, jobsearch, aimem) with ProtectHome = true, zero capabilities,
  # and per-unit ReadOnlyPaths pinning each external entrypoint against runtime
  # self-modification. Guardrails:
  # - ProtectHome = true hides /home completely; only the narrow non-networked
  #   hermes-shared-sync bridge overrides ProtectHome = "read-only" (ADR D-42).
  # - ProtectSystem = "strict" already makes the sops-rendered secrets dir
  #   read-only, so it must NOT be pinned via ReadOnlyPaths (EBUSY during
  #   sops-install-secrets pruning, ADR D-24).
  # - D-06 invariants stay intact: WHATSAPP_READ_ONLY=1, ARM_READ_ONLY_GUARD=1,
  #   GMAIL_MODE=draft-only.
  commsSandboxBase = {
    ProtectSystem = "strict";
    ProtectHome = true;
    PrivateTmp = true;
    PrivateDevices = true;
    NoNewPrivileges = true;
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
    SystemCallArchitectures = "native";
    CapabilityBoundingSet = "";
    AmbientCapabilities = "";
    UMask = "0027";
  };
in
{
  # ADR D-49 (Issue #10): typed declarative contract for external private workloads
  # so imperative /var/lib/* scripts can be promoted to Nix store derivations
  # without editing systemd unit definitions.
  options.piComms.workloads = {
    whatsappSpike = mkWorkloadOption {
      description = "read-only WhatsApp spike listener";
      entrypoint = "/var/lib/comms/whatsapp-spike/listen.mjs";
      workingDirectory = "/var/lib/comms/whatsapp-spike";
      readWritePaths = [ "/var/lib/comms/whatsapp-spike" ];
    };
    digestBoard = mkWorkloadOption {
      description = "daily action digest board";
      entrypoint = "/var/lib/comms/digest-board/server.py";
      workingDirectory = "/var/lib/comms/digest-board";
      readWritePaths = [
        "/var/lib/comms/digest-board"
        "/var/lib/hermes/scripts"
        "/var/lib/hermes/state"
      ];
    };
    jobsearchServe = mkWorkloadOption {
      description = "jobsearch local service";
      entrypoint = "/var/lib/jobsearch/jobsearch/jobsearch/serve.py";
      workingDirectory = "/var/lib/jobsearch/jobsearch";
      readWritePaths = [
        "/var/lib/jobsearch/jobsearch"
        "/var/lib/jobsearch/.cache/Tectonic"
      ];
    };
    resumeDriveSync = mkWorkloadOption {
      description = "resume facts.yaml Google Drive sync";
      entrypoint = "/var/lib/ai-memory/resume/sync_drive.py";
      readWritePaths = [ "/var/lib/ai-memory" ];
    };
  };

  config = {
    users.groups.comms = { };
    users.users.comms = {
      isSystemUser = true;
      group = "comms";
      extraGroups = [ ];
      home = "/var/lib/comms";
      createHome = true;
      description = "Dedicated unprivileged comms services account (WhatsApp listener & digest board)";
    };

    users.groups.jobsearch = { };
    users.users.jobsearch = {
      isSystemUser = true;
      group = "jobsearch";
      extraGroups = [ "hermes-shared" ];
      home = "/var/lib/jobsearch";
      createHome = true;
      description = "Dedicated unprivileged jobsearch-serve account";
    };

    users.groups.photoprism = { };
    users.users.photoprism = {
      isSystemUser = true;
      group = "photoprism";
      description = "Dedicated unprivileged PhotoPrism service account";
    };

    users.users.carlo.extraGroups = [ "comms" "jobsearch" "photoprism" ];

    environment.systemPackages = with pkgs; [
      nodejs
      tectonic
      commsPython
    ];

    systemd.tmpfiles.rules = [
      "d /mnt/ssd/photoprism-storage 0770 photoprism photoprism -"
      "d /var/lib/hermes/scripts 0750 hermes hermes -"
      "d /var/lib/hermes/skills/productivity 0750 hermes hermes -"
      "d /var/lib/comms 0750 comms comms -"
      "d /var/lib/comms/whatsapp-spike 0750 comms comms -"
      "d /var/lib/comms/whatsapp-spike/state 0750 comms comms -"
      "d /var/lib/comms/digest-board 0750 comms comms -"
      "d /var/lib/jobsearch 0750 jobsearch jobsearch -"
      "d /var/lib/jobsearch/.config 0750 jobsearch jobsearch -"
      "d /var/lib/jobsearch/.config/jobsearch 0700 jobsearch jobsearch -"
      "d /var/lib/jobsearch/.cache 0750 jobsearch jobsearch -"
      "d /var/lib/jobsearch/.cache/Tectonic 0755 jobsearch jobsearch -"
    ];

    sops.secrets.pi_tailscale_ip = { };

    sops.templates."digest-board.env" = {
      owner = "comms";
      group = "comms";
      mode = "0400";
      content = ''
        DIGEST_BOARD_HOST=${config.sops.placeholder.pi_tailscale_ip}
      '';
    };

    sops.templates."jobsearch-serve.env" = {
      owner = "jobsearch";
      group = "jobsearch";
      mode = "0400";
      content = ''
        JOBSEARCH_HOST=${config.sops.placeholder.pi_tailscale_ip}
      '';
    };

    sops.templates."photoprism.env" = {
      owner = "photoprism";
      group = "photoprism";
      mode = "0400";
      content = ''
        PHOTOPRISM_HTTP_HOST=${config.sops.placeholder.pi_tailscale_ip}
      '';
    };

    systemd.services.whatsapp-spike-listener = lib.mkIf workloads.whatsappSpike.enable {
      description = "Structurally read-only WhatsApp spike listener (armReadOnlyGuard)";
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      wantedBy = [ "multi-user.target" ];
      unitConfig.ConditionPathExists = workloads.whatsappSpike.entrypoint;
      serviceConfig = commsSandboxBase // {
        Type = "simple";
        User = "comms";
        Group = "comms";
        WorkingDirectory = workloads.whatsappSpike.workingDirectory;
        Environment = [
          "WHATSAPP_READ_ONLY=1"
          "ARM_READ_ONLY_GUARD=1"
          "HERMES_HOME=/var/lib/comms/whatsapp-spike"
          "PATH=/run/current-system/sw/bin"
        ];
        ExecStart = "${pkgs.nodejs}/bin/node ${workloads.whatsappSpike.entrypoint}";
        Restart = "on-failure";
        RestartSec = 15;
        StandardOutput = "journal";
        StandardError = "journal";
        # Baileys auth/session files, SQLite/state, and logs live in the working dir;
        # entrypoint script is pinned read-only to prevent runtime self-modification (D-49).
        ReadWritePaths = workloads.whatsappSpike.readWritePaths;
        ReadOnlyPaths = [ workloads.whatsappSpike.entrypoint ];
      };
    };

    systemd.services.digest-board = lib.mkIf workloads.digestBoard.enable {
      description = "Daily action digest board (draft-only Gmail + read-only WhatsApp)";
      after = [ "network-online.target" "tailscaled.service" "supermemory.service" ];
      wants = [ "network-online.target" ];
      wantedBy = [ "multi-user.target" ];
      unitConfig.ConditionPathExists = workloads.digestBoard.entrypoint;
      serviceConfig = commsSandboxBase // {
        Type = "simple";
        User = "comms";
        Group = "comms";
        WorkingDirectory = workloads.digestBoard.workingDirectory;
        EnvironmentFile = [
          config.sops.templates."digest-board.env".path
        ];
        Environment = [
          "GMAIL_MODE=draft-only"
          "WHATSAPP_READ_ONLY=1"
          "WHATSAPP_SPIKE=/var/lib/comms/whatsapp-spike"
          "HERMES_HOME=/var/lib/hermes"
          "PATH=/run/current-system/sw/bin"
        ];
        ExecStart = "${commsPython}/bin/python3 ${workloads.digestBoard.entrypoint}";
        Restart = "on-failure";
        RestartSec = 15;
        StandardOutput = "journal";
        StandardError = "journal";
        # ADR D-45 (Issue #17): narrow writable scope to digest-board + only the
        # two HERMES_HOME subpaths it writes (scripts/*_ack.json and state/*.json);
        # entrypoint script is pinned read-only (D-49).
        ReadWritePaths = workloads.digestBoard.readWritePaths;
        ReadOnlyPaths = [ workloads.digestBoard.entrypoint ];
      };
    };

    systemd.services.jobsearch-serve = lib.mkIf workloads.jobsearchServe.enable {
      description = "Portfolio & job search local service backed by facts.yaml";
      after = [ "network-online.target" "tailscaled.service" ];
      wants = [ "network-online.target" ];
      wantedBy = [ "multi-user.target" ];
      unitConfig.ConditionPathExists = workloads.jobsearchServe.entrypoint;
      serviceConfig = commsSandboxBase // {
        Type = "simple";
        User = "jobsearch";
        Group = "jobsearch";
        WorkingDirectory = workloads.jobsearchServe.workingDirectory;
        EnvironmentFile = [
          config.sops.templates."jobsearch-serve.env".path
          "-/var/lib/jobsearch/.config/jobsearch/serve.env"
        ];
        Environment = [
          "RESUME_FACTS_PATH=/var/lib/hermes-shared/resume/facts.yaml"
          "PYTHONPATH=${workloads.jobsearchServe.workingDirectory}"
          "TECTONIC_BIN=${pkgs.tectonic}/bin/tectonic"
          "PATH=/run/current-system/sw/bin"
        ];
        ExecStart = "${commsPython}/bin/python3 -m jobsearch.serve --host \${JOBSEARCH_HOST} --port 8770";
        Restart = "on-failure";
        RestartSec = 10;
        RestartPreventExitStatus = 78;
        StandardOutput = "journal";
        StandardError = "journal";
        # SQLite DB + packets/ in the working dir; tectonic cache under
        # /var/lib/jobsearch/.cache/Tectonic; entrypoint pinned read-only (D-49).
        ReadWritePaths = workloads.jobsearchServe.readWritePaths;
        ReadOnlyPaths = [ workloads.jobsearchServe.entrypoint ];
      };
    };

    services.photoprism = {
      enable = true;
      port = 2342;
      originalsPath = "/mnt/ssd/photos";
      storagePath = "/mnt/ssd/photoprism-storage";
      settings = {
        PHOTOPRISM_ADMIN_USER = "carlo";
        PHOTOPRISM_PUBLIC = "false";
        PHOTOPRISM_WORKERS = "1";
        PHOTOPRISM_DISABLE_TENSORFLOW = "true";
        PHOTOPRISM_INDEX_SCHEDULE = "@every 15m";
      };
    };

    systemd.services.photoprism = {
      after = [ "mnt-ssd.mount" "network-online.target" "tailscaled.service" ];
      wants = [ "network-online.target" "tailscaled.service" ];
      # ADR D-45 (Issue #17): clear static PHOTOPRISM_HTTP_HOST so sops-rendered
      # photoprism.env binds PhotoPrism exclusively to pi_tailscale_ip.
      environment.PHOTOPRISM_HTTP_HOST = lib.mkForce null;
      serviceConfig = {
        # ADR D-43 (Issue #7): use static photoprism system user so /mnt/ssd/photoprism-storage
        # can be 0770 photoprism:photoprism instead of world-writable root:root.
        DynamicUser = lib.mkForce false;
        User = lib.mkForce "photoprism";
        Group = lib.mkForce "photoprism";
        UMask = lib.mkForce "0027";
        EnvironmentFile = [
          config.sops.templates."photoprism.env".path
        ];
        ExecStartPre = [
          "${pkgs.util-linux}/bin/mountpoint -q /mnt/ssd"
        ];
      };
    };

    systemd.services.resume-drive-sync = lib.mkIf workloads.resumeDriveSync.enable {
      description = "Sync resume facts.yaml to Google Drive (unprivileged aimem account)";
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      unitConfig = {
        ConditionPathExists = workloads.resumeDriveSync.entrypoint;
        OnFailure = [ "watchdog-alert@%n.service" ];
      };
      serviceConfig = commsSandboxBase // {
        Type = "oneshot";
        User = "aimem";
        Group = "aimem";
        Environment = [
          "RESUME_FACTS_PATH=/var/lib/hermes-shared/resume/facts.yaml"
        ];
        ExecStart = "${commsPython}/bin/python3 ${workloads.resumeDriveSync.entrypoint}";
        # Google Drive OAuth token refresh and state live under /var/lib/ai-memory;
        # entrypoint script is pinned read-only (D-49).
        ReadWritePaths = workloads.resumeDriveSync.readWritePaths;
        ReadOnlyPaths = [ workloads.resumeDriveSync.entrypoint ];
      };
    };

    systemd.timers.resume-drive-sync = lib.mkIf workloads.resumeDriveSync.enable {
      description = "Sync resume facts to Google Drive every 6 hours";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "10min";
        OnUnitActiveSec = "6h";
        Persistent = true;
        Unit = "resume-drive-sync.service";
      };
    };

    systemd.services.hermes-shared-sync = {
      description = "Sync approved read-only carlo assets into /var/lib/hermes-shared for hermes";
      wantedBy = [ "multi-user.target" ];
      before = [ "hermes-gateway.service" "hermes-dashboard.service" ];
      unitConfig.OnFailure = [ "watchdog-alert@%n.service" ];
      serviceConfig = commsSandboxBase // {
        # Documented ADR D-42 exception: non-networked 10-line oneshot bridge copying
        # 2 operator-owned files out of 0700 /home/carlo into /var/lib/hermes-shared.
        ProtectHome = "read-only";
        Type = "oneshot";
        User = "carlo";
        Group = "hermes-shared";
        # Reads /home/carlo (read-only home); writes ONLY to /var/lib/hermes-shared.
        ReadWritePaths = [ "/var/lib/hermes-shared" ];
      };
      script = ''
        set -euo pipefail
        if [ -r /home/carlo/resume/facts.yaml ]; then
          ${pkgs.coreutils}/bin/install -m 0440 /home/carlo/resume/facts.yaml /var/lib/hermes-shared/resume/.facts.yaml.tmp
          ${pkgs.coreutils}/bin/mv -f /var/lib/hermes-shared/resume/.facts.yaml.tmp /var/lib/hermes-shared/resume/facts.yaml
        fi
        if [ -r /home/carlo/bin/agy-run ]; then
          ${pkgs.coreutils}/bin/install -m 0550 /home/carlo/bin/agy-run /var/lib/hermes-shared/bin/.agy-run.tmp
          ${pkgs.coreutils}/bin/mv -f /var/lib/hermes-shared/bin/.agy-run.tmp /var/lib/hermes-shared/bin/agy-run
        fi
      '';
    };

    systemd.paths.hermes-shared-sync = {
      description = "Watch approved carlo assets for /var/lib/hermes-shared sync";
      wantedBy = [ "multi-user.target" ];
      pathConfig.PathChanged = [
        "/home/carlo/resume/facts.yaml"
        "/home/carlo/bin/agy-run"
      ];
    };
  };
}
