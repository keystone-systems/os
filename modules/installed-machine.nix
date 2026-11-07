{
  approved,
  metadata,
  hardware,
}:
{ lib, pkgs, ... }:
let
  p = approved.profile;
  automaticBoot = metadata.automaticBoot or false;
in
{
  imports = [ hardware ];
  networking.hostName = p.hostname;
  networking.hostId = builtins.substring 0 8 metadata.hostID;
  time.timeZone = p.timezone;
  boot.kernelParams = lib.optionals metadata.experimental [ "console=ttyS0,115200n8" ];
  keystone.os = {
    enable = true;
    storage = {
      type = "lvm";
      devices = [ approved.disk.path ];
      swap.size = "0";
    };
    # Production Secure Boot provisioning is separate; this unattended path is
    # explicitly limited to experimental VMs by the live installer policy.
    secureBoot.enable = false;
    tpm.enable = automaticBoot;
    tpm.experimentalVM = automaticBoot;
    tpm.pcrs = lib.mkIf automaticBoot [ 7 ];
    tailscale.enable = false;
    releaseBootstrap.enable = false;
    users.${p.username} = {
      fullName = p.fullName;
      admin = true;
      terminal.enable = false;
      hashedPassword = "!";
    };
  };
  keystone.experimental = lib.mkIf automaticBoot true;
  security.tpm2.enable = lib.mkIf automaticBoot true;
  boot.initrd.systemd.tpm2.enable = lib.mkIf automaticBoot true;
  boot.initrd.availableKernelModules = lib.optionals automaticBoot [
    "tpm_crb"
    "tpm_tis"
  ];
  # Only the runtime path is in the store; the random disk secret is never Nix input.
  disko.devices.disk.root.content.partitions.root.content.passwordFile =
    lib.mkForce "/run/keystone-disk-unlock";
  users.users.root.hashedPassword = lib.mkForce "!";
  services.openssh.settings.PasswordAuthentication = lib.mkForce false;
  services.openssh.settings.KbdInteractiveAuthentication = lib.mkForce false;
  services.k3s = {
    enable = true;
    role = "server";
    extraFlags = [
      "--disable=traefik"
      "--disable=servicelb"
    ];
  };
  environment.systemPackages = [ pkgs.tailscale ];
  keystone.installer.remote = {
    enable = true;
    live = false;
    experimental = metadata.experimental;
  };
  environment.etc."keystone/install-id".text = approved.id;
  system.stateVersion = "25.11";
}
