cfg:
let
  commsUnits = [
    "whatsapp-spike-listener"
    "digest-board"
    "jobsearch-serve"
    "resume-drive-sync"
    "hermes-shared-sync"
  ];
  serviceUsers = [
    "supermemory"
    "supermemory-tailscale-proxy"
    "ai-mem-ingest"
    "ai-mem-publish"
    "skills-mutable-drive-sync"
    "pi-nixos-drive-sync"
    "supermemory-backup"
    "hermes-gateway"
    "hermes-dashboard"
    "hermes-state-snapshot"
    "api-spend-breaker"
    "hermes-trace-eval"
    "staged-coder-watcher"
    "whatsapp-spike-listener"
    "digest-board"
    "jobsearch-serve"
    "resume-drive-sync"
    "hermes-shared-sync"
    "govee-lights"
    "govee-lights-off"
    "govee-lights-astral"
    "llm-arbiter"
  ];
  systemUserNames = [
    "hermes"
    "aimem"
    "comms"
    "jobsearch"
    "photoprism"
    "govee"
    "llm-arbiter"
  ];
  aimemUnits = [
    "supermemory"
    "supermemory-tailscale-proxy"
    "ai-mem-ingest"
    "ai-mem-publish"
    "supermemory-backup"
    "skills-mutable-drive-sync"
    "pi-nixos-drive-sync"
  ];
in
{
  toplevel = cfg.system.build.toplevel.drvPath;
  trustedUsers = cfg.nix.settings.trusted-users;
  nixLd = cfg.programs.nix-ld.enable;
  kernelParams = cfg.boot.kernelParams;
  udevExtraRules = cfg.services.udev.extraRules;

  ssdAutoFormat = cfg.fileSystems."/mnt/ssd".autoFormat;
  ssdOptions = cfg.fileSystems."/mnt/ssd".options;

  rootOptions = cfg.fileSystems."/".options;
  tmpUseTmpfs = cfg.boot.tmp.useTmpfs;
  tmpTmpfsSize = cfg.boot.tmp.tmpfsSize;
  journaldJournalConf = cfg.environment.etc."systemd/journald.conf".text;
  rtlDefaultDeps = cfg.systemd.services.rtl9210-usb-reset.unitConfig.DefaultDependencies;
  rtlRestartIfChanged = cfg.systemd.services.rtl9210-usb-reset.restartIfChanged;
  rtlConditionPathIsMountPoint = cfg.systemd.services.rtl9210-usb-reset.unitConfig.ConditionPathIsMountPoint or null;
  rtlScript = cfg.systemd.services.rtl9210-usb-reset.script;

  sambaOpenFirewall = cfg.services.samba.openFirewall;
  sambaGlobal = cfg.services.samba.settings.global;
  sambaSmbdExecStartPre = cfg.systemd.services.samba-smbd.serviceConfig.ExecStartPre or [ ];
  sambaSmbdWantedBy = cfg.systemd.services.samba-smbd.wantedBy or [ ];
  sambaSmbdPartOf = cfg.systemd.services.samba-smbd.partOf or [ ];

  firewallTrusted = cfg.networking.firewall.trustedInterfaces;
  lanTCPPorts = cfg.networking.firewall.allowedTCPPorts;
  tailscalePorts = cfg.networking.firewall.interfaces.tailscale0.allowedTCPPorts;
  tailscaleFlags = cfg.services.tailscale.extraSetFlags;
  oomd = {
    inherit (cfg.systemd.oomd) enable enableSystemSlice;
  };
  hostManifestText = cfg.environment.etc."host-manifest.md".text;

  systemPackageNames = map (p: p.pname or p.name or "") cfg.environment.systemPackages;

  users = builtins.listToAttrs (
    map (name: {
      inherit name;
      value = {
        inherit (cfg.users.users.${name}) isSystemUser extraGroups;
      };
    }) systemUserNames
  );
  hasHermesSharedGroup = cfg.users.groups ? hermes-shared;

  sops = {
    smMachineIdOwner = cfg.sops.secrets.supermemory_legacy_machine_id.owner;
    smServerEnvMode = cfg.sops.templates."supermemory-server.env".mode;
    smServerEnvContent = cfg.sops.templates."supermemory-server.env".content;
    smClientEnvMode = cfg.sops.templates."supermemory-client.env".mode;
    smClientEnvContent = cfg.sops.templates."supermemory-client.env".content;
    smProxyEnv = {
      inherit (cfg.sops.templates."supermemory-proxy.env") owner group mode content;
    };
    hermesSupermemoryEnv = {
      inherit (cfg.sops.templates."hermes-supermemory.env") owner group mode;
    };
    hermesConfigYaml = cfg.sops.templates."hermes-config.yaml".content;
    localLlmStatusEnv = {
      inherit (cfg.sops.templates."local-llm-status.env") group mode;
    };
    wakePcEnv = {
      inherit (cfg.sops.templates."wake-pc.env") group mode;
    };
    hermesSshKnownHostsMode = cfg.sops.templates."hermes-ssh-known-hosts".mode;
  };

  serviceUsers = builtins.listToAttrs (
    map (name: {
      inherit name;
      value = cfg.systemd.services.${name}.serviceConfig.User or null;
    }) serviceUsers
  );

  supermemoryTailscaleProxy = {
    inherit (cfg.systemd.services.supermemory-tailscale-proxy) after wants wantedBy;
    onFailure = cfg.systemd.services.supermemory-tailscale-proxy.unitConfig.OnFailure or [ ];
    user = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.User or null;
    group = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.Group or null;
    type = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.Type or null;
    restart = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.Restart or null;
    restartSec = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.RestartSec or null;
    environmentFile = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.EnvironmentFile or null;
    execStart = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.ExecStart or "";
    protectSystem = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.ProtectSystem or null;
    protectHome = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.ProtectHome or false;
    privateTmp = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.PrivateTmp or false;
    privateDevices = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.PrivateDevices or false;
    noNewPrivileges = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.NoNewPrivileges or false;
    protectKernelTunables = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.ProtectKernelTunables or false;
    protectKernelModules = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.ProtectKernelModules or false;
    protectControlGroups = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.ProtectControlGroups or false;
    lockPersonality = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.LockPersonality or false;
    restrictSUIDSGID = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.RestrictSUIDSGID or false;
    readWritePaths = cfg.systemd.services.supermemory-tailscale-proxy.serviceConfig.ReadWritePaths or [ ];
  };

  supermemory = {
    wantedBy = cfg.systemd.services.supermemory.wantedBy or [ ];
    timeoutStop = cfg.systemd.services.supermemory.serviceConfig.TimeoutStopSec;
    bindReadOnlyPaths = cfg.systemd.services.supermemory.serviceConfig.BindReadOnlyPaths or [ ];
    memoryHigh = cfg.systemd.services.supermemory.serviceConfig.MemoryHigh or null;
    memoryMax = cfg.systemd.services.supermemory.serviceConfig.MemoryMax or null;
    memorySwapMax = cfg.systemd.services.supermemory.serviceConfig.MemorySwapMax or null;
    oomPolicy = cfg.systemd.services.supermemory.serviceConfig.OOMPolicy or null;
    managedOOMMemoryPressure = cfg.systemd.services.supermemory.serviceConfig.ManagedOOMMemoryPressure or null;
    managedOOMMemoryPressureLimit = cfg.systemd.services.supermemory.serviceConfig.ManagedOOMMemoryPressureLimit or null;
    limitCore = cfg.systemd.services.supermemory.serviceConfig.LimitCORE or null;
    ioSchedulingClass = cfg.systemd.services.supermemory.serviceConfig.IOSchedulingClass or null;
    ioSchedulingPriority = cfg.systemd.services.supermemory.serviceConfig.IOSchedulingPriority or null;
    ioAccounting = cfg.systemd.services.supermemory.serviceConfig.IOAccounting or null;
    ioWriteBandwidthMax = cfg.systemd.services.supermemory.serviceConfig.IOWriteBandwidthMax or null;
    aiMemIngestInterval = cfg.systemd.timers.ai-mem-ingest.timerConfig.OnUnitActiveSec or null;
    execStartPre = cfg.systemd.services.supermemory.serviceConfig.ExecStartPre or [ ];
    onFailure = cfg.systemd.services.supermemory.unitConfig.OnFailure or [ ];
  };

  aimemServices = builtins.listToAttrs (
    map (name: {
      inherit name;
      value = {
        onFailure = cfg.systemd.services.${name}.unitConfig.OnFailure or [ ];
        umask = cfg.systemd.services.${name}.serviceConfig.UMask or null;
        protectKernelLogs = cfg.systemd.services.${name}.serviceConfig.ProtectKernelLogs or false;
        protectClock = cfg.systemd.services.${name}.serviceConfig.ProtectClock or false;
        protectHostname = cfg.systemd.services.${name}.serviceConfig.ProtectHostname or false;
        restrictNamespaces = cfg.systemd.services.${name}.serviceConfig.RestrictNamespaces or false;
        restrictRealtime = cfg.systemd.services.${name}.serviceConfig.RestrictRealtime or false;
        capabilityBoundingSet = cfg.systemd.services.${name}.serviceConfig.CapabilityBoundingSet or null;
        ambientCapabilities = cfg.systemd.services.${name}.serviceConfig.AmbientCapabilities or null;
        systemCallArchitectures = cfg.systemd.services.${name}.serviceConfig.SystemCallArchitectures or null;
      };
    }) aimemUnits
  );

  supermemoryBackupEnv = cfg.systemd.services.supermemory-backup.serviceConfig.Environment or [ ];

  driveMirrors = {
    skillsMutableExecStart = cfg.systemd.services.skills-mutable-drive-sync.serviceConfig.ExecStart;
    skillsMutableTimerUnit = cfg.systemd.timers.skills-mutable-drive-sync.timerConfig.Unit;
    piNixosExecStart = cfg.systemd.services.pi-nixos-drive-sync.serviceConfig.ExecStart;
    piNixosTimerUnit = cfg.systemd.timers.pi-nixos-drive-sync.timerConfig.Unit;
  };

  hermes = builtins.listToAttrs (
    map (name: {
      inherit name;
      value = {
        inherit (cfg.systemd.services.${name}) after;
        user = cfg.systemd.services.${name}.serviceConfig.User;
        supplementaryGroups = cfg.systemd.services.${name}.serviceConfig.SupplementaryGroups or [ ];
        noNewPrivs = cfg.systemd.services.${name}.serviceConfig.NoNewPrivileges;
        umask = cfg.systemd.services.${name}.serviceConfig.UMask;
        protectSystem = cfg.systemd.services.${name}.serviceConfig.ProtectSystem;
        protectHome = cfg.systemd.services.${name}.serviceConfig.ProtectHome;
        privateTmp = cfg.systemd.services.${name}.serviceConfig.PrivateTmp;
        readWritePaths = cfg.systemd.services.${name}.serviceConfig.ReadWritePaths;
        readOnlyPaths = cfg.systemd.services.${name}.serviceConfig.ReadOnlyPaths;
        envFiles = cfg.systemd.services.${name}.serviceConfig.EnvironmentFile;
        environment = cfg.systemd.services.${name}.serviceConfig.Environment or [ ];
        execStart = cfg.systemd.services.${name}.serviceConfig.ExecStart;
      };
    }) [ "hermes-gateway" "hermes-dashboard" ]
  );
  hermesHomePermsPath = cfg.systemd.paths.hermes-home-perms.pathConfig.PathChanged;
  hermesHomePerms = {
    serviceStartLimitInterval = cfg.systemd.services.hermes-home-perms.unitConfig.StartLimitIntervalSec;
    serviceStartLimitBurst = cfg.systemd.services.hermes-home-perms.unitConfig.StartLimitBurst;
    pathChanged = cfg.systemd.paths.hermes-home-perms.pathConfig.PathChanged;
    pathUnit = cfg.systemd.paths.hermes-home-perms.pathConfig.Unit;
    pathTriggerInterval = cfg.systemd.paths.hermes-home-perms.pathConfig.TriggerLimitIntervalSec;
    pathTriggerBurst = cfg.systemd.paths.hermes-home-perms.pathConfig.TriggerLimitBurst;
    timerWantedBy = cfg.systemd.timers.hermes-home-perms.wantedBy;
    timerOnBoot = cfg.systemd.timers.hermes-home-perms.timerConfig.OnBootSec;
    timerInterval = cfg.systemd.timers.hermes-home-perms.timerConfig.OnUnitActiveSec;
    timerUnit = cfg.systemd.timers.hermes-home-perms.timerConfig.Unit;
  };

  watchdogs = {
    hasAntigravityDaemon = cfg.systemd.services ? antigravity-cli-daemon;
    hasWatchdogAlert = cfg.systemd.services ? "watchdog-alert@";
    watchdogOnFailure = cfg.systemd.services.hermes-watchdog.unitConfig.OnFailure;
    snapshot = {
      user = cfg.systemd.services.hermes-state-snapshot.serviceConfig.User;
      group = cfg.systemd.services.hermes-state-snapshot.serviceConfig.Group;
      umask = cfg.systemd.services.hermes-state-snapshot.serviceConfig.UMask;
      noNewPrivs = cfg.systemd.services.hermes-state-snapshot.serviceConfig.NoNewPrivileges;
      onFailure = cfg.systemd.services.hermes-state-snapshot.unitConfig.OnFailure;
      execStart = cfg.systemd.services.hermes-state-snapshot.serviceConfig.ExecStart;
      pathWantedBy = cfg.systemd.paths.hermes-state-snapshot.wantedBy;
      pathChanged = cfg.systemd.paths.hermes-state-snapshot.pathConfig.PathChanged;
      pathUnit = cfg.systemd.paths.hermes-state-snapshot.pathConfig.Unit;
      pathTriggerInterval = cfg.systemd.paths.hermes-state-snapshot.pathConfig.TriggerLimitIntervalSec;
      pathTriggerBurst = cfg.systemd.paths.hermes-state-snapshot.pathConfig.TriggerLimitBurst;
      timerWantedBy = cfg.systemd.timers.hermes-state-snapshot.wantedBy;
      timerUnit = cfg.systemd.timers.hermes-state-snapshot.timerConfig.Unit;
    };
    spendBreaker = {
      user = cfg.systemd.services.api-spend-breaker.serviceConfig.User;
      group = cfg.systemd.services.api-spend-breaker.serviceConfig.Group;
      umask = cfg.systemd.services.api-spend-breaker.serviceConfig.UMask;
      noNewPrivs = cfg.systemd.services.api-spend-breaker.serviceConfig.NoNewPrivileges;
      onFailure = cfg.systemd.services.api-spend-breaker.unitConfig.OnFailure;
      creds = cfg.systemd.services.api-spend-breaker.serviceConfig.LoadCredential;
      execStart = cfg.systemd.services.api-spend-breaker.serviceConfig.ExecStart;
    };
    traceEval = {
      user = cfg.systemd.services.hermes-trace-eval.serviceConfig.User;
      group = cfg.systemd.services.hermes-trace-eval.serviceConfig.Group;
      umask = cfg.systemd.services.hermes-trace-eval.serviceConfig.UMask;
      noNewPrivs = cfg.systemd.services.hermes-trace-eval.serviceConfig.NoNewPrivileges;
      protectSystem = cfg.systemd.services.hermes-trace-eval.serviceConfig.ProtectSystem;
      protectHome = cfg.systemd.services.hermes-trace-eval.serviceConfig.ProtectHome;
      privateTmp = cfg.systemd.services.hermes-trace-eval.serviceConfig.PrivateTmp;
      readWritePaths = cfg.systemd.services.hermes-trace-eval.serviceConfig.ReadWritePaths;
      onFailure = cfg.systemd.services.hermes-trace-eval.unitConfig.OnFailure;
      execStart = cfg.systemd.services.hermes-trace-eval.serviceConfig.ExecStart;
      timerWantedBy = cfg.systemd.timers.hermes-trace-eval.wantedBy;
      timerUnit = cfg.systemd.timers.hermes-trace-eval.timerConfig.Unit;
    };
    watchdogAlert = {
      user = cfg.systemd.services."watchdog-alert@".serviceConfig.User or null;
      group = cfg.systemd.services."watchdog-alert@".serviceConfig.Group or null;
      creds = cfg.systemd.services."watchdog-alert@".serviceConfig.LoadCredential or [ ];
      umask = cfg.systemd.services."watchdog-alert@".serviceConfig.UMask or null;
      noNewPrivileges = cfg.systemd.services."watchdog-alert@".serviceConfig.NoNewPrivileges or false;
      protectSystem = cfg.systemd.services."watchdog-alert@".serviceConfig.ProtectSystem or null;
      protectHome = cfg.systemd.services."watchdog-alert@".serviceConfig.ProtectHome or false;
      privateTmp = cfg.systemd.services."watchdog-alert@".serviceConfig.PrivateTmp or false;
      privateDevices = cfg.systemd.services."watchdog-alert@".serviceConfig.PrivateDevices or false;
      protectKernelTunables = cfg.systemd.services."watchdog-alert@".serviceConfig.ProtectKernelTunables or false;
      protectKernelModules = cfg.systemd.services."watchdog-alert@".serviceConfig.ProtectKernelModules or false;
      protectControlGroups = cfg.systemd.services."watchdog-alert@".serviceConfig.ProtectControlGroups or false;
      protectKernelLogs = cfg.systemd.services."watchdog-alert@".serviceConfig.ProtectKernelLogs or false;
      protectClock = cfg.systemd.services."watchdog-alert@".serviceConfig.ProtectClock or false;
      protectHostname = cfg.systemd.services."watchdog-alert@".serviceConfig.ProtectHostname or false;
      lockPersonality = cfg.systemd.services."watchdog-alert@".serviceConfig.LockPersonality or false;
      restrictSUIDSGID = cfg.systemd.services."watchdog-alert@".serviceConfig.RestrictSUIDSGID or false;
      restrictNamespaces = cfg.systemd.services."watchdog-alert@".serviceConfig.RestrictNamespaces or false;
      restrictRealtime = cfg.systemd.services."watchdog-alert@".serviceConfig.RestrictRealtime or false;
      capabilityBoundingSet = cfg.systemd.services."watchdog-alert@".serviceConfig.CapabilityBoundingSet or null;
      ambientCapabilities = cfg.systemd.services."watchdog-alert@".serviceConfig.AmbientCapabilities or null;
      systemCallArchitectures = cfg.systemd.services."watchdog-alert@".serviceConfig.SystemCallArchitectures or null;
      execStart = cfg.systemd.services."watchdog-alert@".serviceConfig.ExecStart or "";
    };
    hermesWatchdog = {
      inherit (cfg.systemd.services.hermes-watchdog) script;
      noNewPrivileges = cfg.systemd.services.hermes-watchdog.serviceConfig.NoNewPrivileges or false;
      protectSystem = cfg.systemd.services.hermes-watchdog.serviceConfig.ProtectSystem or null;
      protectHome = cfg.systemd.services.hermes-watchdog.serviceConfig.ProtectHome or false;
      privateTmp = cfg.systemd.services.hermes-watchdog.serviceConfig.PrivateTmp or false;
    };
    stagedCoderWatcher = {
      user = cfg.systemd.services.staged-coder-watcher.serviceConfig.User or null;
      group = cfg.systemd.services.staged-coder-watcher.serviceConfig.Group or null;
      umask = cfg.systemd.services.staged-coder-watcher.serviceConfig.UMask or null;
      timeoutStartSec = cfg.systemd.services.staged-coder-watcher.serviceConfig.TimeoutStartSec or null;
      memoryMax = cfg.systemd.services.staged-coder-watcher.serviceConfig.MemoryMax or null;
      cpuQuota = cfg.systemd.services.staged-coder-watcher.serviceConfig.CPUQuota or null;
      onFailure = cfg.systemd.services.staged-coder-watcher.unitConfig.OnFailure or [ ];
      envFiles = cfg.systemd.services.staged-coder-watcher.serviceConfig.EnvironmentFile or [ ];
      creds = cfg.systemd.services.staged-coder-watcher.serviceConfig.LoadCredential or [ ];
      readWritePaths = cfg.systemd.services.staged-coder-watcher.serviceConfig.ReadWritePaths or [ ];
      noNewPrivileges = cfg.systemd.services.staged-coder-watcher.serviceConfig.NoNewPrivileges or false;
      protectSystem = cfg.systemd.services.staged-coder-watcher.serviceConfig.ProtectSystem or null;
      protectHome = cfg.systemd.services.staged-coder-watcher.serviceConfig.ProtectHome or false;
      privateTmp = cfg.systemd.services.staged-coder-watcher.serviceConfig.PrivateTmp or false;
      privateDevices = cfg.systemd.services.staged-coder-watcher.serviceConfig.PrivateDevices or false;
      protectKernelTunables = cfg.systemd.services.staged-coder-watcher.serviceConfig.ProtectKernelTunables or false;
      protectKernelModules = cfg.systemd.services.staged-coder-watcher.serviceConfig.ProtectKernelModules or false;
      protectControlGroups = cfg.systemd.services.staged-coder-watcher.serviceConfig.ProtectControlGroups or false;
      protectKernelLogs = cfg.systemd.services.staged-coder-watcher.serviceConfig.ProtectKernelLogs or false;
      protectClock = cfg.systemd.services.staged-coder-watcher.serviceConfig.ProtectClock or false;
      protectHostname = cfg.systemd.services.staged-coder-watcher.serviceConfig.ProtectHostname or false;
      lockPersonality = cfg.systemd.services.staged-coder-watcher.serviceConfig.LockPersonality or false;
      restrictSUIDSGID = cfg.systemd.services.staged-coder-watcher.serviceConfig.RestrictSUIDSGID or false;
      restrictNamespaces = cfg.systemd.services.staged-coder-watcher.serviceConfig.RestrictNamespaces or false;
      restrictRealtime = cfg.systemd.services.staged-coder-watcher.serviceConfig.RestrictRealtime or false;
      capabilityBoundingSet = cfg.systemd.services.staged-coder-watcher.serviceConfig.CapabilityBoundingSet or null;
      ambientCapabilities = cfg.systemd.services.staged-coder-watcher.serviceConfig.AmbientCapabilities or null;
      systemCallArchitectures = cfg.systemd.services.staged-coder-watcher.serviceConfig.SystemCallArchitectures or null;
      execStart = cfg.systemd.services.staged-coder-watcher.serviceConfig.ExecStart or "";
      timerWantedBy = cfg.systemd.timers.staged-coder-watcher.wantedBy or [ ];
      timerUnit = cfg.systemd.timers.staged-coder-watcher.timerConfig.Unit or null;
      timerOnBootSec = cfg.systemd.timers.staged-coder-watcher.timerConfig.OnBootSec or null;
      timerOnUnitActiveSec = cfg.systemd.timers.staged-coder-watcher.timerConfig.OnUnitActiveSec or null;
      timerPersistent = cfg.systemd.timers.staged-coder-watcher.timerConfig.Persistent or null;
    };
  };

  commsSandbox = builtins.listToAttrs (
    map (name: {
      inherit name;
      value = {
        user = cfg.systemd.services.${name}.serviceConfig.User;
        group = cfg.systemd.services.${name}.serviceConfig.Group or null;
        protectSystem = cfg.systemd.services.${name}.serviceConfig.ProtectSystem;
        protectHome = cfg.systemd.services.${name}.serviceConfig.ProtectHome;
        privateTmp = cfg.systemd.services.${name}.serviceConfig.PrivateTmp;
        privateDevices = cfg.systemd.services.${name}.serviceConfig.PrivateDevices;
        noNewPrivileges = cfg.systemd.services.${name}.serviceConfig.NoNewPrivileges;
        protectKernelTunables = cfg.systemd.services.${name}.serviceConfig.ProtectKernelTunables;
        protectKernelModules = cfg.systemd.services.${name}.serviceConfig.ProtectKernelModules;
        protectControlGroups = cfg.systemd.services.${name}.serviceConfig.ProtectControlGroups;
        protectKernelLogs = cfg.systemd.services.${name}.serviceConfig.ProtectKernelLogs or false;
        protectClock = cfg.systemd.services.${name}.serviceConfig.ProtectClock or false;
        protectHostname = cfg.systemd.services.${name}.serviceConfig.ProtectHostname or false;
        lockPersonality = cfg.systemd.services.${name}.serviceConfig.LockPersonality;
        restrictSUIDSGID = cfg.systemd.services.${name}.serviceConfig.RestrictSUIDSGID;
        restrictNamespaces = cfg.systemd.services.${name}.serviceConfig.RestrictNamespaces or false;
        restrictRealtime = cfg.systemd.services.${name}.serviceConfig.RestrictRealtime or false;
        systemCallArchitectures = cfg.systemd.services.${name}.serviceConfig.SystemCallArchitectures or null;
        capabilityBoundingSet = cfg.systemd.services.${name}.serviceConfig.CapabilityBoundingSet or null;
        ambientCapabilities = cfg.systemd.services.${name}.serviceConfig.AmbientCapabilities or null;
        umask = cfg.systemd.services.${name}.serviceConfig.UMask or null;
        readWritePaths = cfg.systemd.services.${name}.serviceConfig.ReadWritePaths;
        readOnlyPaths = cfg.systemd.services.${name}.serviceConfig.ReadOnlyPaths or [ ];
        onFailure = cfg.systemd.services.${name}.unitConfig.OnFailure or [ ];
        environment = cfg.systemd.services.${name}.serviceConfig.Environment or [ ];
        execStart = cfg.systemd.services.${name}.serviceConfig.ExecStart or "";
      };
    }) commsUnits
  );

  piCommsWorkloads = cfg.piComms.workloads;

  photoprism = {
    inherit (cfg.systemd.services.photoprism) after wantedBy;
    dynamicUser = cfg.systemd.services.photoprism.serviceConfig.DynamicUser;
    hostEnv = cfg.systemd.services.photoprism.environment.PHOTOPRISM_HTTP_HOST or null;
    importPathEnv = cfg.systemd.services.photoprism.environment.PHOTOPRISM_IMPORT_PATH or null;
    envFiles = cfg.systemd.services.photoprism.serviceConfig.EnvironmentFile or [ ];
    timeoutStartSec = cfg.systemd.services.photoprism.serviceConfig.TimeoutStartSec or null;
    onFailure = cfg.systemd.services.photoprism.unitConfig.OnFailure or [ ];
    noNewPrivileges = cfg.systemd.services.photoprism.serviceConfig.NoNewPrivileges or false;
    protectSystem = cfg.systemd.services.photoprism.serviceConfig.ProtectSystem or null;
    protectHome = cfg.systemd.services.photoprism.serviceConfig.ProtectHome or false;
    privateTmp = cfg.systemd.services.photoprism.serviceConfig.PrivateTmp or false;
    privateDevices = cfg.systemd.services.photoprism.serviceConfig.PrivateDevices or false;
    protectKernelTunables = cfg.systemd.services.photoprism.serviceConfig.ProtectKernelTunables or false;
    protectKernelModules = cfg.systemd.services.photoprism.serviceConfig.ProtectKernelModules or false;
    protectControlGroups = cfg.systemd.services.photoprism.serviceConfig.ProtectControlGroups or false;
    protectKernelLogs = cfg.systemd.services.photoprism.serviceConfig.ProtectKernelLogs or false;
    protectClock = cfg.systemd.services.photoprism.serviceConfig.ProtectClock or false;
    protectHostname = cfg.systemd.services.photoprism.serviceConfig.ProtectHostname or false;
    lockPersonality = cfg.systemd.services.photoprism.serviceConfig.LockPersonality or false;
    restrictSUIDSGID = cfg.systemd.services.photoprism.serviceConfig.RestrictSUIDSGID or false;
    restrictNamespaces = cfg.systemd.services.photoprism.serviceConfig.RestrictNamespaces or false;
    restrictRealtime = cfg.systemd.services.photoprism.serviceConfig.RestrictRealtime or false;
    capabilityBoundingSet = cfg.systemd.services.photoprism.serviceConfig.CapabilityBoundingSet or null;
    ambientCapabilities = cfg.systemd.services.photoprism.serviceConfig.AmbientCapabilities or null;
    systemCallArchitectures = cfg.systemd.services.photoprism.serviceConfig.SystemCallArchitectures or null;
    readWritePaths = cfg.systemd.services.photoprism.serviceConfig.ReadWritePaths or [ ];
  };

  bluetoothEnable = cfg.hardware.bluetooth.enable;
  hasBluetoothGroup = cfg.users.groups ? bluetooth;

  goveeLights = {
    after = cfg.systemd.services.govee-lights.after or [ ];
    wants = cfg.systemd.services.govee-lights.wants or [ ];
    user = cfg.systemd.services.govee-lights.serviceConfig.User;
    group = cfg.systemd.services.govee-lights.serviceConfig.Group;
    supplementaryGroups = cfg.systemd.services.govee-lights.serviceConfig.SupplementaryGroups or [ ];
    protectSystem = cfg.systemd.services.govee-lights.serviceConfig.ProtectSystem;
    protectHome = cfg.systemd.services.govee-lights.serviceConfig.ProtectHome;
    privateTmp = cfg.systemd.services.govee-lights.serviceConfig.PrivateTmp;
    privateDevices = cfg.systemd.services.govee-lights.serviceConfig.PrivateDevices;
    privateNetwork = cfg.systemd.services.govee-lights.serviceConfig.PrivateNetwork;
    noNewPrivileges = cfg.systemd.services.govee-lights.serviceConfig.NoNewPrivileges;
    umask = cfg.systemd.services.govee-lights.serviceConfig.UMask;
    capabilityBoundingSet = cfg.systemd.services.govee-lights.serviceConfig.CapabilityBoundingSet;
    ambientCapabilities = cfg.systemd.services.govee-lights.serviceConfig.AmbientCapabilities;
    restrictNamespaces = cfg.systemd.services.govee-lights.serviceConfig.RestrictNamespaces;
    restrictRealtime = cfg.systemd.services.govee-lights.serviceConfig.RestrictRealtime;
    protectKernelLogs = cfg.systemd.services.govee-lights.serviceConfig.ProtectKernelLogs;
    protectClock = cfg.systemd.services.govee-lights.serviceConfig.ProtectClock;
    protectHostname = cfg.systemd.services.govee-lights.serviceConfig.ProtectHostname;
    systemCallArchitectures = cfg.systemd.services.govee-lights.serviceConfig.SystemCallArchitectures;
    restrictAddressFamilies = cfg.systemd.services.govee-lights.serviceConfig.RestrictAddressFamilies or [ ];
    onFailure = cfg.systemd.services.govee-lights.unitConfig.OnFailure or [ ];
    envFiles = cfg.systemd.services.govee-lights.serviceConfig.EnvironmentFile or [ ];
    execStart = cfg.systemd.services.govee-lights.serviceConfig.ExecStart or "";
    offTimerUnit = cfg.systemd.timers.govee-lights-off.timerConfig.Unit;
    astralTimerUnit = cfg.systemd.timers.govee-lights-astral.timerConfig.Unit;
    sopsEnv = {
      inherit (cfg.sops.templates."govee-lights.env") owner group mode;
    };
    sopsDevices = {
      inherit (cfg.sops.templates."govee-devices.json") owner group mode;
    };
  };

  digestBoard = {
    user = cfg.systemd.services.digest-board.serviceConfig.User;
    group = cfg.systemd.services.digest-board.serviceConfig.Group;
    supplementaryGroups = cfg.systemd.services.digest-board.serviceConfig.SupplementaryGroups or [ ];
    protectSystem = cfg.systemd.services.digest-board.serviceConfig.ProtectSystem;
    protectHome = cfg.systemd.services.digest-board.serviceConfig.ProtectHome;
    privateTmp = cfg.systemd.services.digest-board.serviceConfig.PrivateTmp;
    privateDevices = cfg.systemd.services.digest-board.serviceConfig.PrivateDevices;
    noNewPrivileges = cfg.systemd.services.digest-board.serviceConfig.NoNewPrivileges;
    umask = cfg.systemd.services.digest-board.serviceConfig.UMask;
    capabilityBoundingSet = cfg.systemd.services.digest-board.serviceConfig.CapabilityBoundingSet;
    ambientCapabilities = cfg.systemd.services.digest-board.serviceConfig.AmbientCapabilities;
    restrictNamespaces = cfg.systemd.services.digest-board.serviceConfig.RestrictNamespaces;
    restrictRealtime = cfg.systemd.services.digest-board.serviceConfig.RestrictRealtime;
    protectKernelLogs = cfg.systemd.services.digest-board.serviceConfig.ProtectKernelLogs;
    protectClock = cfg.systemd.services.digest-board.serviceConfig.ProtectClock;
    protectHostname = cfg.systemd.services.digest-board.serviceConfig.ProtectHostname;
    systemCallArchitectures = cfg.systemd.services.digest-board.serviceConfig.SystemCallArchitectures;
    onFailure = cfg.systemd.services.digest-board.unitConfig.OnFailure or [ ];
    after = cfg.systemd.services.digest-board.after;
    envFiles = cfg.systemd.services.digest-board.serviceConfig.EnvironmentFile or [ ];
    environment = cfg.systemd.services.digest-board.serviceConfig.Environment or [ ];
    readWritePaths = cfg.systemd.services.digest-board.serviceConfig.ReadWritePaths;
    execStart = cfg.systemd.services.digest-board.serviceConfig.ExecStart or "";
    sopsEnv = {
      inherit (cfg.sops.templates."digest-board.env") owner group mode;
    };
  };

  jobsearchServe = {
    user = cfg.systemd.services.jobsearch-serve.serviceConfig.User;
    group = cfg.systemd.services.jobsearch-serve.serviceConfig.Group;
    supplementaryGroups = cfg.systemd.services.jobsearch-serve.serviceConfig.SupplementaryGroups or [ ];
    protectSystem = cfg.systemd.services.jobsearch-serve.serviceConfig.ProtectSystem;
    protectHome = cfg.systemd.services.jobsearch-serve.serviceConfig.ProtectHome;
    privateTmp = cfg.systemd.services.jobsearch-serve.serviceConfig.PrivateTmp;
    privateDevices = cfg.systemd.services.jobsearch-serve.serviceConfig.PrivateDevices;
    noNewPrivileges = cfg.systemd.services.jobsearch-serve.serviceConfig.NoNewPrivileges;
    umask = cfg.systemd.services.jobsearch-serve.serviceConfig.UMask;
    capabilityBoundingSet = cfg.systemd.services.jobsearch-serve.serviceConfig.CapabilityBoundingSet;
    ambientCapabilities = cfg.systemd.services.jobsearch-serve.serviceConfig.AmbientCapabilities;
    restrictNamespaces = cfg.systemd.services.jobsearch-serve.serviceConfig.RestrictNamespaces;
    restrictRealtime = cfg.systemd.services.jobsearch-serve.serviceConfig.RestrictRealtime;
    protectKernelLogs = cfg.systemd.services.jobsearch-serve.serviceConfig.ProtectKernelLogs;
    protectClock = cfg.systemd.services.jobsearch-serve.serviceConfig.ProtectClock;
    protectHostname = cfg.systemd.services.jobsearch-serve.serviceConfig.ProtectHostname;
    systemCallArchitectures = cfg.systemd.services.jobsearch-serve.serviceConfig.SystemCallArchitectures;
    restartPreventExitStatus = cfg.systemd.services.jobsearch-serve.serviceConfig.RestartPreventExitStatus or null;
    onFailure = cfg.systemd.services.jobsearch-serve.unitConfig.OnFailure or [ ];
    after = cfg.systemd.services.jobsearch-serve.after;
    envFiles = cfg.systemd.services.jobsearch-serve.serviceConfig.EnvironmentFile or [ ];
    environment = cfg.systemd.services.jobsearch-serve.serviceConfig.Environment or [ ];
    readWritePaths = cfg.systemd.services.jobsearch-serve.serviceConfig.ReadWritePaths;
    execStart = cfg.systemd.services.jobsearch-serve.serviceConfig.ExecStart or "";
    sopsEnv = {
      inherit (cfg.sops.templates."jobsearch-serve.env") owner group mode;
    };
  };

  llmArbiter = {
    user = cfg.systemd.services.llm-arbiter.serviceConfig.User;
    group = cfg.systemd.services.llm-arbiter.serviceConfig.Group;
    supplementaryGroups = cfg.systemd.services.llm-arbiter.serviceConfig.SupplementaryGroups or [ ];
    protectSystem = cfg.systemd.services.llm-arbiter.serviceConfig.ProtectSystem;
    protectHome = cfg.systemd.services.llm-arbiter.serviceConfig.ProtectHome;
    privateTmp = cfg.systemd.services.llm-arbiter.serviceConfig.PrivateTmp;
    privateDevices = cfg.systemd.services.llm-arbiter.serviceConfig.PrivateDevices;
    noNewPrivileges = cfg.systemd.services.llm-arbiter.serviceConfig.NoNewPrivileges;
    umask = cfg.systemd.services.llm-arbiter.serviceConfig.UMask;
    capabilityBoundingSet = cfg.systemd.services.llm-arbiter.serviceConfig.CapabilityBoundingSet;
    ambientCapabilities = cfg.systemd.services.llm-arbiter.serviceConfig.AmbientCapabilities;
    restrictNamespaces = cfg.systemd.services.llm-arbiter.serviceConfig.RestrictNamespaces;
    restrictRealtime = cfg.systemd.services.llm-arbiter.serviceConfig.RestrictRealtime;
    protectKernelLogs = cfg.systemd.services.llm-arbiter.serviceConfig.ProtectKernelLogs;
    protectClock = cfg.systemd.services.llm-arbiter.serviceConfig.ProtectClock;
    protectHostname = cfg.systemd.services.llm-arbiter.serviceConfig.ProtectHostname;
    systemCallArchitectures = cfg.systemd.services.llm-arbiter.serviceConfig.SystemCallArchitectures;
    restrictAddressFamilies = cfg.systemd.services.llm-arbiter.serviceConfig.RestrictAddressFamilies or [ ];
    onFailure = cfg.systemd.services.llm-arbiter.unitConfig.OnFailure or [ ];
    after = cfg.systemd.services.llm-arbiter.after;
    envFiles = cfg.systemd.services.llm-arbiter.serviceConfig.EnvironmentFile or [ ];
    environment = cfg.systemd.services.llm-arbiter.serviceConfig.Environment or [ ];
    readWritePaths = cfg.systemd.services.llm-arbiter.serviceConfig.ReadWritePaths;
    execStart = cfg.systemd.services.llm-arbiter.serviceConfig.ExecStart or "";
    sopsEnv = {
      inherit (cfg.sops.templates."llm-arbiter.env") owner group mode;
    };
  };

  supermemoryMcpHttp =
    let
      svc = cfg.systemd.services.supermemory-mcp-http;
      sc = svc.serviceConfig;
      execStart = sc.ExecStart or "";
      lanPorts = cfg.networking.firewall.allowedTCPPorts;
      tsPorts = cfg.networking.firewall.interfaces.tailscale0.allowedTCPPorts;
      onFailure = svc.unitConfig.OnFailure or [ ];
      envTpl = cfg.sops.templates."supermemory-mcp-http.env";
    in
    assert builtins.match ".*--host 127\\.0\\.0\\.1 --port 6768.*" execStart != null;
    assert builtins.match ".*0\\.0\\.0\\.0.*" execStart == null;
    assert (sc.DynamicUser or false);
    assert (sc.NoNewPrivileges or false);
    assert (sc.PrivateTmp or false);
    assert (sc.PrivateDevices or false);
    assert (sc.ProtectSystem or "") == "strict";
    assert (sc.ProtectHome or false);
    assert (sc.ProtectKernelTunables or false);
    assert (sc.ProtectKernelModules or false);
    assert (sc.ProtectControlGroups or false);
    assert (sc.ProtectKernelLogs or false);
    assert (sc.ProtectClock or false);
    assert (sc.ProtectHostname or false);
    assert (sc.LockPersonality or false);
    assert (sc.RestrictSUIDSGID or false);
    assert (sc.RestrictNamespaces or false);
    assert (sc.RestrictRealtime or false);
    assert (sc.RestrictAddressFamilies or [ ]) == [ "AF_INET" ];
    assert (sc.CapabilityBoundingSet or null) == "";
    assert (sc.AmbientCapabilities or null) == "";
    assert (sc.SystemCallArchitectures or "") == "native";
    assert (sc.UMask or "") == "0077";
    assert (sc.MemoryHigh or null) == "128M";
    assert (sc.MemoryMax or null) == "256M";
    assert builtins.elem "watchdog-alert@%n.service" onFailure;
    assert !(builtins.elem 80 lanPorts);
    assert !(builtins.elem 443 lanPorts);
    assert !(builtins.elem 6768 lanPorts);
    assert !(builtins.elem 6768 tsPorts);
    assert (!cfg.services.wslSweRemoteMcp.enable)
      || builtins.elem "SUPERMEMORY_MCP_EXTRA_SUBPATH_DISCOVERY=/swe:mcp:swe" (sc.Environment or [ ]);
    assert envTpl.owner == "root";
    assert envTpl.group == "root";
    assert envTpl.mode == "0400";
    {
      enabled = cfg.services.supermemoryRemoteMcp.enable;
      inherit execStart onFailure;
      dynamicUser = sc.DynamicUser;
      noNewPrivileges = sc.NoNewPrivileges;
      privateTmp = sc.PrivateTmp;
      privateDevices = sc.PrivateDevices;
      protectSystem = sc.ProtectSystem;
      protectHome = sc.ProtectHome;
      protectKernelTunables = sc.ProtectKernelTunables;
      protectKernelModules = sc.ProtectKernelModules;
      protectControlGroups = sc.ProtectControlGroups;
      protectKernelLogs = sc.ProtectKernelLogs;
      protectClock = sc.ProtectClock;
      protectHostname = sc.ProtectHostname;
      lockPersonality = sc.LockPersonality;
      restrictSUIDSGID = sc.RestrictSUIDSGID;
      restrictNamespaces = sc.RestrictNamespaces;
      restrictRealtime = sc.RestrictRealtime;
      restrictAddressFamilies = sc.RestrictAddressFamilies;
      capabilityBoundingSet = sc.CapabilityBoundingSet;
      ambientCapabilities = sc.AmbientCapabilities;
      systemCallArchitectures = sc.SystemCallArchitectures;
      umask = sc.UMask;
      memoryHigh = sc.MemoryHigh;
      memoryMax = sc.MemoryMax;
      environment = sc.Environment or [ ];
      envOwner = envTpl.owner;
      envGroup = envTpl.group;
      envMode = envTpl.mode;
      envContent = envTpl.content;
    };

  wslSweMcpHttp =
    let
      enabled = cfg.services.wslSweRemoteMcp.enable;
      lanPorts = cfg.networking.firewall.allowedTCPPorts;
      tsPorts = cfg.networking.firewall.interfaces.tailscale0.allowedTCPPorts;
    in
    assert !(builtins.elem 6769 lanPorts);
    assert !(builtins.elem 6769 tsPorts);
    if !enabled then
      {
        inherit enabled;
        unitDefined = cfg.systemd.services ? wsl-swe-mcp-http;
      }
    else
      let
        svc = cfg.systemd.services.wsl-swe-mcp-http;
        sc = svc.serviceConfig;
        execStart = sc.ExecStart or "";
        onFailure = svc.unitConfig.OnFailure or [ ];
        envTpl = cfg.sops.templates."wsl-swe-mcp-http.env";
      in
      assert builtins.match ".*--host 127\\.0\\.0\\.1 --port 6769 --base-path /swe.*" execStart != null;
      assert builtins.elem "WSL_SWE_MCP_BASE_PATH=/swe" (sc.Environment or [ ]);
      assert builtins.match ".*0\\.0\\.0\\.0.*" execStart == null;
      assert (sc.User or "") == "hermes";
      assert (sc.Group or "") == "hermes";
      assert (sc.NoNewPrivileges or false);
      assert (sc.PrivateTmp or false);
      assert (sc.PrivateDevices or false);
      assert (sc.ProtectSystem or "") == "strict";
      assert (sc.ProtectHome or false);
      assert (sc.ProtectKernelTunables or false);
      assert (sc.ProtectKernelModules or false);
      assert (sc.ProtectControlGroups or false);
      assert (sc.ProtectKernelLogs or false);
      assert (sc.ProtectClock or false);
      assert (sc.ProtectHostname or false);
      assert (sc.LockPersonality or false);
      assert (sc.RestrictSUIDSGID or false);
      assert (sc.RestrictNamespaces or false);
      assert (sc.RestrictRealtime or false);
      assert (sc.RestrictAddressFamilies or [ ]) == [ "AF_INET" "AF_INET6" ];
      assert (sc.CapabilityBoundingSet or null) == "";
      assert (sc.AmbientCapabilities or null) == "";
      assert (sc.SystemCallArchitectures or "") == "native";
      assert (sc.UMask or "") == "0077";
      assert (sc.MemoryHigh or null) == "128M";
      assert (sc.MemoryMax or null) == "256M";
      assert (sc.ReadWritePaths or [ ]) == [ ];
      assert builtins.elem "watchdog-alert@%n.service" onFailure;
      assert envTpl.owner == "root";
      assert envTpl.group == "root";
      assert envTpl.mode == "0400";
      {
        inherit enabled execStart onFailure;
        environment = sc.Environment or [ ];
        unitDefined = true;
        user = sc.User;
        group = sc.Group;
        restrictAddressFamilies = sc.RestrictAddressFamilies;
        readWritePaths = sc.ReadWritePaths or [ ];
        envOwner = envTpl.owner;
        envGroup = envTpl.group;
        envMode = envTpl.mode;
        envContent = envTpl.content;
      };

  driveWearMonitor =
    let
      enabled = cfg.services.drive-wear-monitor.enable;
    in
    if !enabled then
      {
        inherit enabled;
        unitDefined = cfg.systemd.services ? drive-wear-monitor;
      }
    else
      let
        svc = cfg.systemd.services.drive-wear-monitor;
        sc = svc.serviceConfig;
        timer = cfg.systemd.timers.drive-wear-monitor;
        tc = timer.timerConfig;
        onFailure = svc.unitConfig.OnFailure or [ ];
      in
      assert (sc.Type or "") == "oneshot";
      assert (sc.ProtectSystem or "") == "strict";
      assert (sc.PrivateTmp or false);
      assert (sc.NoNewPrivileges or false);
      assert builtins.elem "/mnt/ssd" (sc.ReadWritePaths or [ ]);
      assert builtins.elem "timers.target" (timer.wantedBy or [ ]);
      assert (tc.Persistent or false);
      assert tc.OnCalendar != null;
      assert builtins.elem "watchdog-alert@%n.service" onFailure;
      assert builtins.elem "smartmontools" (map (p: p.pname or p.name or "") cfg.environment.systemPackages);
      {
        inherit enabled onFailure;
        type = sc.Type;
        protectSystem = sc.ProtectSystem or null;
        privateTmp = sc.PrivateTmp or false;
        noNewPrivileges = sc.NoNewPrivileges or false;
        readWritePaths = sc.ReadWritePaths or [ ];
        timerWantedBy = timer.wantedBy or [ ];
        timerPersistent = tc.Persistent or null;
        timerOnCalendar = tc.OnCalendar or null;
        smartmontools = builtins.elem "smartmontools" (map (p: p.pname or p.name or "") cfg.environment.systemPackages);
      };

  tmpfilesRules = cfg.systemd.tmpfiles.rules;
}
