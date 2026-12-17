# Keystone OS TPM Module
#
# Handles TPM-based disk encryption enrollment and automatic unlock.
# Provides enrollment commands and status checking.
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
  cfg = osCfg.tpm;

  # Convert PCR list to comma-separated string for systemd-cryptenroll
  tpmPCRString = lib.concatStringsSep "," (map toString cfg.pcrs);

  # The device every enrollment script and status check operates on. Derived
  # from the initrd's own LUKS table rather than guessed from storage.type:
  # hosts bring their own disko layouts, so a guess keyed on the storage
  # backend targets devices that do not exist. Found live on ks-test-delltop
  # (2026-08-02): the guess produced /dev/disk/by-partlabel/disk-root-root on
  # a host whose only LUKS device is disk-disk1-crypted, so every enrollment
  # tool was inoperable there. The initrd table is what actually unlocks at
  # boot, which makes it the one authoritative answer.
  # Preference order: the explicit option, then the two names storage.nix
  # itself produces (`credstore` on ZFS and `cryptroot` on managed LVM), then
  # a host's single self-declared device.
  luksDevices = config.boot.initrd.luks.devices;
  primaryVolume =
    let
      raw =
        if cfg.credstoreDevice != null then
          {
            name = baseNameOf cfg.credstoreDevice;
            device = cfg.credstoreDevice;
          }
        else if luksDevices ? credstore then
          {
            name = "credstore";
            device = luksDevices.credstore.device;
          }
        else if luksDevices ? cryptroot then
          {
            name = "cryptroot";
            device = luksDevices.cryptroot.device;
          }
        else if length (attrNames luksDevices) == 1 then
          let
            k = head (attrNames luksDevices);
          in
          {
            name = k;
            device = luksDevices.${k}.device;
          }
        else
          null;
    in
    if raw == null then
      null
    else
      raw
      // {
        name = if hasPrefix "/dev/zvol/" raw.device then removePrefix "/dev/zvol/" raw.device else raw.name;
      };
  credstoreDevice = if primaryVolume != null then primaryVolume.device else null;

  # Helper to create executable substituted scripts
  makeExecutableScript =
    name: src: substitutions:
    pkgs.runCommand name { } ''
      cp ${pkgs.replaceVars src substitutions} $out
      chmod +x $out
    '';

  # Recovery key enrollment script
  enrollRecoveryScript = makeExecutableScript "enroll-recovery.sh" ./scripts/enroll-recovery.sh {
    systemd_cryptenroll = "${pkgs.systemd}/bin/systemd-cryptenroll";
    bootctl = "${pkgs.systemd}/bin/bootctl";
    credstoreDevice = credstoreDevice;
    tpmPCRs = tpmPCRString;
  };

  # Password enrollment script
  enrollPasswordScript = makeExecutableScript "enroll-password.sh" ./scripts/enroll-password.sh {
    cryptsetup = "${pkgs.cryptsetup}/bin/cryptsetup";
    systemd_cryptenroll = "${pkgs.systemd}/bin/systemd-cryptenroll";
    bootctl = "${pkgs.systemd}/bin/bootctl";
    credstoreDevice = credstoreDevice;
    tpmPCRs = tpmPCRString;
  };

  # TPM enrollment script
  enrollTpmScript = makeExecutableScript "enroll-tpm.sh" ./scripts/enroll-tpm.sh {
    cryptsetup = "${pkgs.cryptsetup}/bin/cryptsetup";
    systemd_cryptenroll = "${pkgs.systemd}/bin/systemd-cryptenroll";
    bootctl = "${pkgs.systemd}/bin/bootctl";
    credstoreDevice = credstoreDevice;
    tpmPCRs = tpmPCRString;
  };

  # FIDO2 enrollment script
  enrollFido2Script = makeExecutableScript "enroll-fido2.sh" ./scripts/enroll-fido2.sh {
    cryptsetup = "${pkgs.cryptsetup}/bin/cryptsetup";
    systemd_cryptenroll = "${pkgs.systemd}/bin/systemd-cryptenroll";
    bootctl = "${pkgs.systemd}/bin/bootctl";
    credstoreDevice = credstoreDevice;
  };

  mkEnroll =
    name: script:
    pkgs.writeShellScriptBin name ''
      set -euo pipefail
      ${script} "$@"
      if [ "$(id -u)" -eq 0 ] && [ -d /run/systemd/system ]; then
        if ! ${pkgs.systemd}/bin/systemctl restart keystone-trust-collector.service; then
          echo "warning: enrollment succeeded, but keystone-trust-collector.service failed to refresh status" >&2
        fi
      fi
    '';
in
{
  config = mkIf (osCfg.enable && cfg.enable) {
    assertions = [
      {
        assertion = credstoreDevice != null;
        message = ''
          keystone.os.tpm cannot determine which LUKS device to enroll: the
          host declares ${toString (length (attrNames luksDevices))} initrd
          LUKS devices (${concatStringsSep ", " (attrNames luksDevices)}) and
          none is named `credstore`. Set keystone.os.tpm.credstoreDevice.
        '';
      }
      {
        assertion = length cfg.pcrs > 0;
        message = "TPM enrollment requires at least one PCR to bind to";
      }
      {
        assertion = all (pcr: pcr >= 0 && pcr <= 23) cfg.pcrs;
        message = "TPM PCR values must be in the range 0-23";
      }
    ];

    keystone.os.trustCollector.volumes = optional (primaryVolume != null) {
      inherit (primaryVolume) name device;
      primary = true;
      optional = false;
    };

    # Register TPM enrollment notification via the keystone notification system.
    # The keystone-trust-collector service writes the marker file when TPM is
    # enrolled; the notification is suppressed automatically once enrollment is
    # complete.
    keystone.os.notifications.items = [
      {
        id = "tpm-enrollment";
        title = "TPM Enrollment Required";
        body = ''
          +--------------------------------------------------------------------------+
          | [!] WARNING: TPM ENROLLMENT NOT CONFIGURED                              |
          +--------------------------------------------------------------------------+
          |                                                                          |
          | Your system is using the default LUKS password "keystone" which is      |
          | publicly known and provides NO security.                                |
          |                                                                          |
          | To secure your encrypted disk, you MUST complete TPM enrollment:        |
          |                                                                          |
          |   Option 1: Generate recovery key (recommended)                         |
          |      $ sudo keystone-enroll-recovery                                    |
          |                                                                          |
          |   Option 2: Set custom password                                         |
          |      $ sudo keystone-enroll-password                                    |
          |                                                                          |
          | After enrollment:                                                        |
          |   * Default "keystone" password will be removed                         |
          |   * Disk will unlock automatically via TPM on boot                      |
          |   * Recovery credential available if TPM fails                          |
          |                                                                          |
          | Documentation: /usr/share/doc/keystone/tpm-enrollment.md                |
          |                                                                          |
          +--------------------------------------------------------------------------+
        '';
        markerFile = "/var/lib/keystone/tpm-enrollment-complete";
      }
    ];

    # SECURITY: TPM auto-unlock is not active until explicit enrollment via one of
    # the commands below. The tpm2-device=auto crypttab hint in storage.nix tells
    # systemd-cryptsetup to attempt TPM unlock, but when no TPM token is enrolled
    # in the LUKS header, it falls back to password (fallbackToPassword = true).
    environment.systemPackages = [
      (mkEnroll "keystone-enroll-recovery" enrollRecoveryScript)
      (mkEnroll "keystone-enroll-password" enrollPasswordScript)
      (mkEnroll "keystone-enroll-tpm" enrollTpmScript)
      (mkEnroll "keystone-enroll-fido2" enrollFido2Script)
    ];
  };
}
