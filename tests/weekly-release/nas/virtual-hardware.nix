{ lib, ... }:
{
  boot.initrd.availableKernelModules = [
    "virtio_pci"
    "virtio_blk"
    "virtio_scsi"
    "ahci"
    "sd_mod"
  ];
  boot.loader.systemd-boot.enable = true;
  boot.loader.efi.canTouchEfiVariables = false;
  fileSystems."/" = {
    device = "/dev/disk/by-label/nixos";
    fsType = "ext4";
  };
  fileSystems."/boot" = {
    device = "/dev/disk/by-label/ESP";
    fsType = "vfat";
  };
  keystone.nas.dataDevice = "/dev/vdb";
  keystone.weeklyUpdate = {
    enable = true;
    manifestURL = "http://10.0.2.2:23300/manifest.json";
    publicKeyFile = "/var/lib/keystone-update/public.pem";
    deferForSessions = false;
  };
  networking.useDHCP = lib.mkDefault true;
  # Test-only credentials are delivered through the QEMU SMBIOS credential channel.
  systemd.services.twin-ssh-key = {
    wantedBy = [ "multi-user.target" ];
    before = [ "sshd.service" ];
    serviceConfig = {
      Type = "oneshot";
      ImportCredential = [
        "ssh.authorized_keys.root"
        "keystone.release-public-key"
      ];
    };
    script = ''
      install -d -m 0700 /root/.ssh
      install -m 0600 "$CREDENTIALS_DIRECTORY/ssh.authorized_keys.root" /root/.ssh/authorized_keys
      install -d -m 0755 /var/lib/keystone-update
      install -m 0644 "$CREDENTIALS_DIRECTORY/keystone.release-public-key" /var/lib/keystone-update/public.pem
    '';
  };
  boot.kernelParams = [ "console=ttyS0" ];
}
