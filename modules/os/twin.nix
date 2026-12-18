# Shared digital-twin override contract (`keystone.os.twin`).
#
# Encodes the minimal, documented set of overrides that a QEMU/KVM digital twin
# structurally requires while keeping real host NixOS configurations intact
# (zero drift from production modules).
#
# Allowed overrides:
# - Virtual block-device paths and reduced sizes (handled by `lib.mkTwin` so
#   vdev count and `zpool.*.mode` are never altered)
# - Reduced swap, ZFS ARC cap, `refreservation` headroom, and kubelet
#   `system-reserved` headroom
# - Secure Boot / TPM disabled until OVMF+swtpm keys are wired
# - Metal-only hardware daemons disabled (`smartd`, `fwupd`, `bolt`, `fprintd`)
# - Initrd virtio `/dev/disk/by-id/virtio-TWIN*` udev rule for `zpool import -d`
#
# Forbidden overrides (enforced by convention and tests):
# - Changing pool count, vdev mode (`stripe`/`mirror`/`raidz*`), dataset tree,
#   mountpoints, containerd snapshotter choice, or K3s role.
{
  config,
  lib,
  ...
}:
let
  cfg = config.keystone.os.twin;
in
{
  options.keystone.os.twin = {
    enable = lib.mkEnableOption "Keystone digital-twin override contract";

    secretValues = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      description = ''
        Optional deterministic secret values for `keystone.secrets.provided.<name>`
        when running in twin mode (e.g. sharing a single token value between
        `k3s-server-token` and `k3s-agent-token`, or supplying valid YAML/JSON
        for structured secrets like `livekit-key-file`). Undeclared names
        automatically receive `"twin-secret-<name>"`.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    disko.testMode = lib.mkDefault true;

    # Lanzaboote signs against /var/lib/sbctl keys that a disposable twin
    # cannot decrypt without the metal host key. Fall back to systemd-boot.
    keystone.os.secureBoot.enable = lib.mkForce false;
    keystone.os.tpm.enable = lib.mkForce false;
    # Without a TPM device (/dev/tpmrm0), `tailscaled --encrypt-state` crashes at boot.
    keystone.os.tailscale.encryptState = lib.mkForce false;
    boot.loader.systemd-boot.enable = lib.mkDefault true;

    # Virtio disks expose no SMART telemetry; smartd exits 17 on Type=notify.
    services.smartd.enable = lib.mkForce false;
    services.fwupd.enable = lib.mkForce false;
    services.hardware.bolt.enable = lib.mkForce false;
    services.fprintd.enable = lib.mkForce false;

    # Virtio disks created by NixOS/Disko VM tests carry no serial by default,
    # so `zpool import -d /dev/disk/by-id` finds nothing without a stable alias.
    boot.initrd.services.udev.rules = ''
      KERNEL=="vd[a-z]*", SUBSYSTEM=="block", SYMLINK+="disk/by-id/virtio-TWIN%k"
    '';
  };
}
