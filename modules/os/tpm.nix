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
    python3 = "${pkgs.python3}/bin/python3";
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

  sealCredentialPackage = pkgs.writeShellScriptBin "keystone-seal-credential" ''
    set -euo pipefail

    DEFAULT_PCRS=${escapeShellArg cfg.credentialPcrs}
    DEFAULT_DIR="/etc/credstore.encrypted"

    usage() {
      cat <<EOF
    Usage: keystone-seal-credential <name> [--pcrs <spec>] [--dir /etc/credstore.encrypted] [--apply]

    Seal a secret from stdin into a TPM2-bound systemd-creds credential file.
    Defaults to dry-run unless --apply is passed.

    Arguments:
      <name>         Credential name (must match ^[a-zA-Z0-9._-]+$; writes <dir>/<name>.cred)

    Options:
      --pcrs <spec>  TPM2 PCR specification (default: $DEFAULT_PCRS)
      --dir <path>   Output directory (default: $DEFAULT_DIR)
      --apply        Actually seal the credential (requires root)
      -h, --help     Show this help message
    EOF
    }

    name=""
    pcrs="$DEFAULT_PCRS"
    dir="$DEFAULT_DIR"
    apply=0

    while [ $# -gt 0 ]; do
      case "$1" in
        --pcrs)
          shift
          pcrs="''${1:?--pcrs requires a PCR specification}"
          ;;
        --pcrs=*)
          pcrs="''${1#--pcrs=}"
          ;;
        --dir)
          shift
          dir="''${1:?--dir requires a directory path}"
          ;;
        --dir=*)
          dir="''${1#--dir=}"
          ;;
        --apply)
          apply=1
          ;;
        -h|--help)
          usage
          exit 0
          ;;
        -*)
          echo "error: unknown option: $1" >&2
          usage >&2
          exit 2
          ;;
        *)
          if [ -z "$name" ]; then
            name="$1"
          else
            echo "error: unexpected positional argument: $1" >&2
            usage >&2
            exit 2
          fi
          ;;
      esac
      shift
    done

    if [ -z "$name" ]; then
      echo "error: credential <name> is required" >&2
      usage >&2
      exit 2
    fi

    if [[ ! "$name" =~ ^[a-zA-Z0-9._-]+$ ]] || [ "$name" = "." ] || [ "$name" = ".." ]; then
      echo "error: invalid credential name '$name' (must match ^[a-zA-Z0-9._-]+$)" >&2
      exit 2
    fi

    if [ -z "$pcrs" ]; then
      echo "error: --pcrs must not be empty" >&2
      exit 2
    fi

    if [ -z "$dir" ]; then
      echo "error: --dir must not be empty" >&2
      exit 2
    fi

    cred_path="$dir/$name.cred"

    if [ "$apply" -eq 0 ]; then
      echo "=== keystone-seal-credential (DRY-RUN) ==="
      echo "  Name:            $name"
      echo "  TPM2 PCRs:       $pcrs"
      echo "  Credential path: $cred_path"
      echo ""
      echo "  To seal interactively or from stdin, re-run as root with --apply:"
      echo "    sudo keystone-seal-credential $name --pcrs $pcrs --dir $dir --apply"
      exit 0
    fi

    if [ "$(${pkgs.coreutils}/bin/id -u)" -ne 0 ]; then
      echo "error: --apply requires root (run with sudo)" >&2
      exit 1
    fi

    if [ -L "$dir" ]; then
      echo "error: refusing to use symlink destination directory: $dir" >&2
      exit 1
    fi
    if [ ! -d "$dir" ]; then
      ${pkgs.coreutils}/bin/mkdir -m 0700 -p "$dir"
    fi

    tmp_cred="$(${pkgs.coreutils}/bin/mktemp -p "$dir" ".$name.cred.XXXXXX")"
    cleanup_tmp() {
      ${pkgs.coreutils}/bin/rm -f "$tmp_cred"
    }
    trap cleanup_tmp EXIT
    ${pkgs.coreutils}/bin/chmod 0600 "$tmp_cred"

    if [ -t 0 ]; then
      secret=""
      printf 'Enter secret for %s (hidden): ' "$name" >&2
      IFS= read -r -s secret
      echo "" >&2
      if [ -z "$secret" ]; then
        echo "error: empty secret" >&2
        exit 1
      fi
      printf '%s' "$secret" | ${pkgs.systemd}/bin/systemd-creds encrypt --name="$name" --with-key=tpm2 --tpm2-pcrs="$pcrs" - "$tmp_cred"
      unset secret
    else
      # Stream redirected stdin intact (supports multi-line secrets such as PEM/JSON).
      tmp_in="$(${pkgs.coreutils}/bin/mktemp -p /dev/shm ".ks-seal-in.XXXXXX" 2>/dev/null || ${pkgs.coreutils}/bin/mktemp)"
      trap '${pkgs.coreutils}/bin/rm -f "$tmp_cred" "$tmp_in"' EXIT
      ${pkgs.coreutils}/bin/chmod 0600 "$tmp_in"
      ${pkgs.coreutils}/bin/cat > "$tmp_in"
      if [ ! -s "$tmp_in" ]; then
        echo "error: empty secret" >&2
        exit 1
      fi
      ${pkgs.systemd}/bin/systemd-creds encrypt --name="$name" --with-key=tpm2 --tpm2-pcrs="$pcrs" "$tmp_in" "$tmp_cred"
      ${pkgs.coreutils}/bin/rm -f "$tmp_in"
    fi

    ${pkgs.coreutils}/bin/chmod 0600 "$tmp_cred"
    ${pkgs.coreutils}/bin/mv -Tf "$tmp_cred" "$cred_path"
    trap - EXIT
    echo "Sealed TPM2 credential to $cred_path (name: $name, PCRs: $pcrs)."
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
      sealCredentialPackage
    ];
  };
}
