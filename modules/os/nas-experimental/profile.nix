{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.keystone.nas;
in
{
  imports = [ ./update.nix ];
  options.keystone.nas = {
    dataDevice = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Disposable twin data disk. Existing physical pools are configured by the customer.";
    };
  };
  config = {
    system.stateVersion = "26.05";
    boot.supportedFilesystems = [ "zfs" ];
    boot.zfs.forceImportRoot = false;
    boot.zfs.devNodes = "/dev/disk/by-id";
    networking.firewall.interfaces.cni0.allowedTCPPorts = [ 9100 ];
    services.openssh.enable = true;
    services.openssh.settings.PasswordAuthentication = false;
    services.k3s = {
      enable = lib.mkDefault true;
      role = "server";
      extraFlags = [
        "--disable=traefik"
        "--disable=servicelb"
        "--default-local-storage-path=/srv/keystone/apps"
      ];
    };
    environment.systemPackages = with pkgs; [
      kubectl
      fluxcd
      jq
    ];
    services.prometheus.exporters.node = {
      enable = true;
      enabledCollectors = [
        "systemd"
        "textfile"
      ];
      extraFlags = [ "--collector.textfile.directory=/var/lib/keystone-update/metrics" ];
    };
    systemd.tmpfiles.rules = [ "d /var/lib/keystone-update/metrics 0755 root root -" ];
    systemd.services.keystone-inventory = {
      wantedBy = [ "multi-user.target" ];
      serviceConfig.Type = "oneshot";
      script = ''
        mkdir -p /var/lib/keystone-update/metrics
        printf 'keystone_host_info{revision="%s",host="%s"} 1\n' \
          '${
            if config.system.configurationRevision == null then
              "unknown"
            else
              config.system.configurationRevision
          }' '${config.networking.hostName}' \
          > /var/lib/keystone-update/metrics/host.prom.tmp
        mv /var/lib/keystone-update/metrics/host.prom.tmp /var/lib/keystone-update/metrics/host.prom
      '';
    };
    systemd.services.keystone-nas-storage = lib.mkIf (cfg.dataDevice != null) {
      description = "Provision disposable NAS twin storage";
      wantedBy = [ "multi-user.target" ];
      before = [ "k3s.service" ];
      path = [
        config.boot.zfs.package
        pkgs.util-linux
      ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
      };
      script = ''
        if ! zpool list rpool >/dev/null 2>&1; then
          if ! zpool import -N rpool; then
            # Creation is allowed only for an explicitly selected blank test disk.
            test -z "$(wipefs --noheadings --output TYPE ${lib.escapeShellArg cfg.dataDevice})"
            zpool create -m none rpool ${lib.escapeShellArg cfg.dataDevice}
          fi
        fi
        if ! zfs list rpool/apps >/dev/null 2>&1; then
          zfs create -o mountpoint=/srv/keystone/apps -o compression=zstd rpool/apps
        fi
        zfs mount -a
      '';
    };
    systemd.services.k3s = lib.mkIf (cfg.dataDevice != null) {
      requires = [ "keystone-nas-storage.service" ];
      after = [ "keystone-nas-storage.service" ];
    };
  };
}
