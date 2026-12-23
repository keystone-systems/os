# Keystone OS Trust Posture Collector Module
#
# Runs the sandboxed host-agnostic trust posture collector on boot, NixOS
# activation, periodic 6h timer, and post-enrollment/post-unlock hooks.
# Inspects TPM2, Secure Boot, LUKS2 credstore volumes contributed by other
# modules, and tailscaled --encrypt-state; writes Prometheus textfile metrics,
# /var/lib/keystone/{tpm-enrollment-complete,disk-unlock-status.json}, and
# change-only + weekly snapshot JSON audit events to journald.
#
{
  lib,
  config,
  pkgs,
  ...
}:
with lib;
let
  osCfg = config.keystone.os;
  cfg = osCfg.trustCollector;

  enabled =
    osCfg.enable
    && (
      cfg.enable
      || osCfg.tpm.enable
      || cfg.volumes != [ ]
      || config.services.prometheus.exporters.node.enable
    );
  textfileDir = toString cfg.textfileDirectory;

  collectorVolumes = map (v: {
    inherit (v)
      name
      device
      primary
      optional
      ;
  }) cfg.volumes;

  collectorVolumesFile = pkgs.writeText "keystone-trust-volumes.json" (
    builtins.toJSON collectorVolumes
  );

  afterServices = filter (s: s != null) (map (v: v.afterService) cfg.volumes);
  trustCollectorScript = ./scripts/keystone-trust-collector.py;

  pow2 = n: foldl' (acc: _: acc * 2) 1 (genList (_: 0) n);
  pcrListToMask = pcrs: foldl' (acc: p: acc + (pow2 p)) 0 (unique pcrs);
  boolToInt = b: if b then "1" else "0";

  declaredLuksPcrMask = pcrListToMask osCfg.tpm.pcrs;
  declaredPcrProfileStringent = elem 0 osCfg.tpm.pcrs && elem 2 osCfg.tpm.pcrs;
  declaredTailscaleEncryptState =
    config.services.tailscale.enable
    && (
      elem "--encrypt-state" config.services.tailscale.extraDaemonFlags
      || elem "--encrypt-state=true" config.services.tailscale.extraDaemonFlags
    );
  declaredTpmPinRequired = osCfg.tpm.requirePin;

  sopsYubiKeyRecipients = unique (
    filter (hasPrefix "age1yubikey1") (
      concatMap (reg: reg.ageRecipients or [ ]) (attrValues config.keystone.hardwareKeyRegistrations)
    )
  );
  sopsYubiKeyRecipientCount = length sopsYubiKeyRecipients;

  initrdLuks = config.boot.initrd.luks.devices;
  primaryCollectorVolume = findFirst (v: v.primary) null cfg.volumes;
  canonicalVolumeName =
    luksName:
    let
      dev = initrdLuks.${luksName}.device or "";
    in
    if hasPrefix "/dev/zvol/" dev then
      removePrefix "/dev/zvol/" dev
    else if luksName == "credstore" && primaryCollectorVolume != null then
      primaryCollectorVolume.name
    else
      luksName;

  hardwareKeyLuks = filterAttrs (
    _: entry: entry.enrollments != { }
  ) config.keystone.hardwareKeyState.luks;

  declaredFido2Lines = mapAttrsToList (
    luksName: entry:
    let
      vol = canonicalVolumeName luksName;
      count = length (attrNames entry.enrollments);
    in
    ''keystone_trust_declared_luks_fido2_slots{volume="${vol}"} ${toString count}''
  ) hardwareKeyLuks;

  declaredPromFile = pkgs.writeText "keystone_trust_declared.prom" (
    concatStringsSep "\n" (
      [
        "# HELP keystone_trust_declared_luks_pcr_mask Declared LUKS2 TPM2 PCR bitmask (from keystone.os.tpm.pcrs)."
        "# TYPE keystone_trust_declared_luks_pcr_mask gauge"
        "keystone_trust_declared_luks_pcr_mask ${toString declaredLuksPcrMask}"
        "# HELP keystone_trust_declared_pcr_profile_stringent Whether the host declares stringent PCRs including PCR 0 and 2 (1=yes, 0=no)."
        "# TYPE keystone_trust_declared_pcr_profile_stringent gauge"
        "keystone_trust_declared_pcr_profile_stringent ${boolToInt declaredPcrProfileStringent}"
        "# HELP keystone_trust_declared_tailscale_encrypt_state Whether tailscaled --encrypt-state is declared enabled (1=yes, 0=no)."
        "# TYPE keystone_trust_declared_tailscale_encrypt_state gauge"
        "keystone_trust_declared_tailscale_encrypt_state ${boolToInt declaredTailscaleEncryptState}"
        "# HELP keystone_trust_declared_tpm_pin_required Whether the host declares a TPM2 PIN requirement (1=yes, 0=no)."
        "# TYPE keystone_trust_declared_tpm_pin_required gauge"
        "keystone_trust_declared_tpm_pin_required ${boolToInt declaredTpmPinRequired}"
        "# HELP keystone_trust_declared_sops_yubikey_recipients Number of unique hardware YubiKey age recipients declared in keystone.hardwareKeyRegistrations."
        "# TYPE keystone_trust_declared_sops_yubikey_recipients gauge"
        "keystone_trust_declared_sops_yubikey_recipients ${toString sopsYubiKeyRecipientCount}"
      ]
      ++ optionals (declaredFido2Lines != [ ]) (
        [
          "# HELP keystone_trust_declared_luks_fido2_slots Number of declared FIDO2 YubiKey LUKS2 enrollments per volume from keystone.hardwareKeyState."
          "# TYPE keystone_trust_declared_luks_fido2_slots gauge"
        ]
        ++ declaredFido2Lines
      )
    )
    + "\n"
  );
in
{
  options.keystone.os.trustCollector = {
    enable = mkEnableOption "host trust posture collector (also auto-enabled when TPM, encrypted pools, or Prometheus node exporter are enabled)";

    textfileDirectory = mkOption {
      type = types.path;
      default = config.keystone.os.metrics.textfileDirectory;
      defaultText = literalExpression "config.keystone.os.metrics.textfileDirectory";
      description = "Directory for Prometheus textfile collector metrics.";
    };

    volumes = mkOption {
      type = types.listOf (
        types.submodule {
          options = {
            name = mkOption {
              type = types.str;
              description = "Human-readable LUKS2 credstore volume name (e.g. rpool/credstore).";
            };
            device = mkOption {
              type = types.str;
              description = "Block device path inspected with cryptsetup luksDump.";
            };
            primary = mkOption {
              type = types.bool;
              default = false;
              description = "Whether this volume drives enrollment marker and disk-unlock-status.json.";
            };
            optional = mkOption {
              type = types.bool;
              default = false;
              description = "Whether absence of this volume is non-fatal.";
            };
            afterService = mkOption {
              type = types.nullOr types.str;
              default = null;
              description = "Optional systemd service unit name to order keystone-trust-collector.service after.";
            };
          };
        }
      );
      default = [ ];
      internal = true;
      description = "LUKS2 credstore volumes inspected by keystone-trust-collector.";
    };
  };

  config = mkIf enabled {
    # Create state and cryptsetup metadata lock directories (the default textfile
    # directory is created centrally by keystone.os.metrics.textfileDirectory).
    systemd.tmpfiles.rules = [
      "d /var/lib/keystone 0755 root root -"
      "d /run/cryptsetup 0700 root root -"
    ]
    ++ optional (cfg.textfileDirectory != config.keystone.os.metrics.textfileDirectory) (
      "d ${textfileDir} 0755 root root -"
    );

    # Atomically write declared trust posture as a real 0644 file on every boot
    # and nixos-rebuild switch (systemd-tmpfiles C+ does not overwrite existing
    # regular files).
    system.activationScripts.keystone-trust-declared-metrics = {
      deps = [ "specialfs" ];
      text = ''
        ${pkgs.coreutils}/bin/install -d -m 0755 -o root -g root ${escapeShellArg textfileDir}
        tmp="$(${pkgs.coreutils}/bin/mktemp -p ${escapeShellArg textfileDir} .keystone_trust_declared.prom.XXXXXX)"
        ${pkgs.coreutils}/bin/install -m 0644 -o root -g root ${declaredPromFile} "$tmp"
        ${pkgs.coreutils}/bin/mv -Tf "$tmp" ${escapeShellArg "${textfileDir}/keystone_trust_declared.prom"}
      '';
    };

    # Re-run the sandboxed trust collector on NixOS activation (restartTriggers
    # on a non-RemainAfterExit oneshot is a no-op during switch-to-configuration).
    system.activationScripts.keystone-trust-collector = {
      deps = [ "specialfs" ];
      text = ''
        if [ -d /run/systemd/system ]; then
          ${pkgs.systemd}/bin/systemctl start --no-block keystone-trust-collector.service 2>/dev/null || true
        fi
      '';
    };

    # Sandboxed host-agnostic trust posture collector: inspects TPM2, Secure Boot,
    # LUKS2 credstore headers, and tailscaled --encrypt-state; writes 0644
    # Prometheus textfile metrics atomically and emits change-only + weekly
    # snapshot JSON audit events to journald (SyslogIdentifier=keystone-trust-audit).
    systemd.services.keystone-trust-collector = {
      description = "Collect host TPM2, Secure Boot, LUKS2, and Tailscale trust posture metrics";
      wantedBy = [ "multi-user.target" ];
      after = [
        "local-fs.target"
        "tailscaled.service"
      ]
      ++ afterServices;
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${pkgs.python3}/bin/python3 ${trustCollectorScript} --volumes-file ${collectorVolumesFile} --output-prom ${escapeShellArg "${textfileDir}/keystone_trust.prom"} --state-dir /var/lib/keystone --cryptsetup-bin ${pkgs.cryptsetup}/bin/cryptsetup --systemctl-bin ${pkgs.systemd}/bin/systemctl --systemd-cat-bin ${pkgs.systemd}/bin/systemd-cat";
        TimeoutStartSec = "60s";
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        PrivateNetwork = true;
        NoNewPrivileges = true;
        ProtectKernelModules = true;
        ProtectKernelLogs = true;
        ProtectControlGroups = true;
        RestrictNamespaces = true;
        RestrictRealtime = true;
        RestrictSUIDSGID = true;
        LockPersonality = true;
        RestrictAddressFamilies = [ "AF_UNIX" ];
        SystemCallArchitectures = "native";
        ReadWritePaths = [
          "/var/lib/keystone"
          textfileDir
          "/run/cryptsetup"
        ];
      };
    };

    systemd.timers.keystone-trust-collector = {
      description = "Periodic host trust posture collection (every 6h, persistent)";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "00/6:00:00";
        Persistent = true;
        RandomizedDelaySec = "5m";
      };
    };
  };
}
