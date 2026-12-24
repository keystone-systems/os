# Podman container runtime for keystone hosts.
#
# Enables rootless Podman with fuse-overlayfs (required for ZFS), disables
# Docker.
{
  config,
  lib,
  pkgs,
  options,
  ...
}:
with lib;
let
  osCfg = config.keystone.os;
  cfg = osCfg.containers;
in
{
  options.keystone.os.containers = {
    enable = mkOption {
      type = types.bool;
      default = osCfg.enable && osCfg.hostKind != "server";
      defaultText = literalExpression ''config.keystone.os.enable && config.keystone.os.hostKind != "server"'';
      description = "Enable Podman container runtime (enabled by default on workstations/laptops; defaults to false on servers/K3s nodes)";
    };
  };

  config = mkIf (osCfg.enable && cfg.enable) {
    virtualisation.containers.enable = true;
    # CRITICAL: fuse-overlayfs required for rootless podman on ZFS — kernel
    # overlayfs cannot mount on ZFS for unprivileged users (permission denied).
    virtualisation.containers.storage.settings.storage.options.mount_program =
      "${pkgs.fuse-overlayfs}/bin/fuse-overlayfs";
    virtualisation.docker.enable = lib.mkForce false;
    virtualisation.podman = {
      enable = true;
      # Provides the `docker` CLI shim so existing docker-based tooling
      # (scripts, compose files, IDE integrations) works transparently
      # against podman. Safe because `virtualisation.docker.enable` is
      # forced off above, so the shim never collides with real Docker.
      dockerCompat = true;
      dockerSocket.enable = true;
      defaultNetwork.settings.dns_enabled = true;
    };

    # Grant the admin user membership in the `podman` group. The group
    # itself is already created by the upstream podman module
    # (nixos/modules/virtualisation/podman/default.nix declares
    # `users.groups.podman = { };` unconditionally when virtualisation.podman
    # is enabled), so no `users.groups.podman = {};` is needed here.
    #
    # Non-admin wheel users do NOT get this automatically — hardware/service
    # access follows `admin = true`, not sudo. See
    # conventions/process.user-groups.md.
    keystone.os._autoUserGroups.adminOnly = [ "podman" ];

    environment.systemPackages = with pkgs; [
      dive
      docker-compose
    ];
  };
}
