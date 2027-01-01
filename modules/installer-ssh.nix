{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.keystone.installer.remote;
  dispatcher = pkgs.writeShellScriptBin "keystone-install-dispatch" ''
    exec ${pkgs.python3}/bin/python3 -I ${./os/scripts/installer.py} --config /etc/keystone/installer.json
  '';
  worker = pkgs.writeShellApplication {
    name = "keystone-install-worker";
    runtimeInputs = with pkgs; [
      bash
      coreutils
      util-linux
      jq
      nix
      git
      cryptsetup
      lvm2
      kmod
      nixos-install-tools
      python3
      systemd
      efibootmgr
      sbctl
      sbsigntool
      openssl
      tpm2-tools
    ];
    text = ''
      export KEYSTONE_SOURCE=${cfg.source}
      export KEYSTONE_AUTOMATIC_BOOT=${if cfg.automaticBoot then "experimental-vm" else "manual"}
      export KEYSTONE_BOOT_HELPER=${./os/scripts/installer-boot.py}
      export KEYSTONE_SECURE_BOOT_HELPER=${./os/scripts/secure-install-boot.py}
      export KEYSTONE_BOOT_PREDICTOR=${./os/scripts/ovmf-pcr7.py}
      export KEYSTONE_TPM_PLUGIN_PATH=${pkgs.systemd}/lib/cryptsetup
      ${lib.optionalString (
        cfg.sourceArchive != null
      ) "export KEYSTONE_SOURCE_ARCHIVE=${cfg.sourceArchive}"}
      exec ${pkgs.bash}/bin/bash ${./os/scripts/install-worker.sh} /var/lib/keystone-onboard
    '';
  };
  admin = pkgs.writeShellScript "keystone-bootstrap-dispatch" ''
    exec /run/current-system/sw/bin/keystone-admin --bootstrap
  '';
in
{
  imports = [
    ./os/privileged-approval.nix
    ./os/remote-administration.nix
  ];
  options.keystone.installer.bootstrapPassword = lib.mkOption {
    type = lib.types.nullOr lib.types.str;
    default = null;
    description = "Explicit live bootstrap password override; null generates a unique per-boot one-time password on the ISO.";
  };
  options.keystone.installer.remote = {
    enable = lib.mkEnableOption "unified SSH installer";
    live = lib.mkOption {
      type = lib.types.bool;
      default = false;
    };
    experimental = lib.mkOption {
      type = lib.types.bool;
      default = false;
    };
    automaticBoot = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Experimental VM-only UEFI reboot and TPM2 unlock. Not a production Secure Boot policy.";
    };
    rootBootstrap = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Allow legacy unrestricted root/password bootstrap on a trusted setup LAN only.";
    };
    sourceArchive = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "Locked platform source roots retained in the installer and installed system closure.";
    };
    source = lib.mkOption {
      type = lib.types.path;
      default = ../.;
      description = "OS flake source preserved for standalone installation.";
    };
  };
  config = lib.mkIf cfg.enable {
    system.extraDependencies = lib.optional (cfg.sourceArchive != null) cfg.sourceArchive;
    assertions = [
      {
        assertion = !cfg.automaticBoot || (cfg.live && cfg.experimental);
        message = "Automatic installer TPM boot currently requires an explicitly experimental live VM ISO.";
      }
      {
        assertion = !cfg.rootBootstrap || cfg.live;
        message = "Root bootstrap is only permitted on the live installer.";
      }
    ];
    keystone.security.remoteAdministration = {
      enable = true;
      hostKeyFile = /var/lib/keystone-onboard/ssh_host_ed25519_key.pub;
      allowSoftwareDebug = cfg.experimental;
      credentials = {
        owner = {
          description = "Primary owner SSH credential";
          canEnroll = true;
        };
        recovery.description = "Separate offline recovery credential";
      }
      // lib.genAttrs [ "device-1" "device-2" "device-3" "device-4" ] (_: {
        description = "Additional administrator device";
        canEnroll = true;
        enrollmentTarget = true;
      });
      installerDispatcher = "${dispatcher}/bin/keystone-install-dispatch";
    };
    environment.etc."keystone/installer.json".text = builtins.toJSON {
      stateDirectory = "/var/lib/keystone-onboard";
      inherit (cfg) live experimental rootBootstrap;
      systemctl = "${pkgs.systemd}/bin/systemctl";
      sshKeygen = "${pkgs.openssh}/bin/ssh-keygen";
      openssl = "${pkgs.openssl}/bin/openssl";
      lsblk = "${pkgs.util-linux}/bin/lsblk";
      loginctl = "${pkgs.systemd}/bin/loginctl";
      pkill = "${pkgs.procps}/bin/pkill";
      usermod = "${pkgs.shadow}/bin/usermod";
      admin = "/run/current-system/sw/bin/keystone-admin";
      zoneinfo = "${pkgs.tzdata}/share/zoneinfo";
      python = "${pkgs.python3}/bin/python3";
      bootSecurityHelper = "${./os/scripts/boot-security.py}";
      secureBootHelper = "${./os/scripts/secure-install-boot.py}";
      bootPredictor = "${./os/scripts/ovmf-pcr7.py}";
      tpmPluginPath = "${pkgs.systemd}/lib/cryptsetup";
    };
    systemd.tmpfiles.rules = [ "d /var/lib/keystone-onboard 0700 root root -" ];
    systemd.services.keystone-boot-security-observe = lib.mkIf (!cfg.live) {
      description = "Publish observed public Keystone boot security state";
      wantedBy = [ "multi-user.target" ];
      after = [ "local-fs.target" ];
      # systemd script units do not inherit the interactive system profile.
      # The read-only helper invokes these fixed tools by name.
      path = with pkgs; [
        tpm2-tools
        util-linux
        cryptsetup
        systemd
      ];
      serviceConfig = {
        Type = "oneshot";
        UMask = "0077";
        RuntimeDirectory = "keystone";
        RuntimeDirectoryMode = "0755";
        RuntimeDirectoryPreserve = "yes";
      };
      script = ''
        ${pkgs.python3}/bin/python3 -I ${./os/scripts/boot-security.py} --state-directory /var/lib/keystone-onboard --secure-helper ${./os/scripts/secure-install-boot.py} --predictor ${./os/scripts/ovmf-pcr7.py} --tpm-plugin ${pkgs.systemd}/lib/cryptsetup > /run/keystone/boot-security.tmp
        ${pkgs.coreutils}/bin/chmod 0644 /run/keystone/boot-security.tmp
        ${pkgs.coreutils}/bin/mv /run/keystone/boot-security.tmp /run/keystone/boot-security.json
      '';
    };
    environment.systemPackages = [
      pkgs.tpm2-tools
      pkgs.cryptsetup
      pkgs.util-linux
    ];
    security.sudo.extraRules = [
      {
        users = [
          "ks-admin-owner"
          "ks-admin-recovery"
        ]
        ++ lib.optional cfg.live "ks-bootstrap";
        runAs = "root";
        commands = [
          {
            command = "${dispatcher}/bin/keystone-install-dispatch \"\"";
            options = [ "NOPASSWD" ];
          }
        ];
      }
    ];
    users.users.ks-bootstrap = lib.mkIf cfg.live {
      isSystemUser = true;
      group = "keystone-admin";
      shell = pkgs.bashInteractive;
      home = "/var/empty";
      createHome = false;
      initialPassword = config.keystone.installer.bootstrapPassword;
    };
    # NixOS disables pam_unix when the global SSH password setting is false.
    # Keep PAM verification available for the explicit bootstrap Match block;
    # OpenSSH still rejects password authentication for every other account.
    security.pam.services.sshd.unixAuth = lib.mkIf cfg.live (lib.mkForce true);
    services.openssh.settings.PasswordAuthentication = lib.mkDefault false;
    services.openssh.settings.KbdInteractiveAuthentication = lib.mkDefault false;
    services.openssh.hostKeys = lib.mkForce [
      {
        type = "ed25519";
        path = "/var/lib/keystone-onboard/ssh_host_ed25519_key";
      }
    ];
    services.openssh.extraConfig = lib.mkIf cfg.live ''
      Match User ks-bootstrap
        AuthenticationMethods password
        PasswordAuthentication yes
        KbdInteractiveAuthentication no
        ForceCommand ${admin}
        DisableForwarding yes
        PermitTTY no
        PermitUserRC no
        MaxSessions 1
      Match all
    '';
    services.avahi = {
      enable = true;
      settings.publish.disable-publishing = false;
      extraServiceFiles.keystone = ''
        <?xml version="1.0" standalone='no'?>
        <!DOCTYPE service-group SYSTEM "avahi-service.dtd">
        <service-group><name replace-wildcards="yes">Keystone on %h</name><service><type>_keystone._tcp</type><port>22</port><txt-record>version=2</txt-record><txt-record>transport=ssh</txt-record><txt-record>mode=${
          if cfg.live then "installer" else "installed-host"
        }</txt-record><txt-record>claimed=${
          if cfg.live then "false" else "true"
        }</txt-record></service></service-group>
      '';
    };
    systemd.services.keystone-bootstrap-close = lib.mkIf cfg.live {
      description = "Close temporary bootstrap access after owner verification";
      serviceConfig = {
        Type = "oneshot";
        ExecStartPre = "${pkgs.coreutils}/bin/sleep 1";
        ExecStart = "${pkgs.python3}/bin/python3 -I ${./os/scripts/installer.py} --config /etc/keystone/installer.json --close-bootstrap";
      };
    };
    systemd.services.keystone-bootstrap-restore = lib.mkIf cfg.live {
      wantedBy = [ "multi-user.target" ];
      before = [ "sshd.service" ];
      serviceConfig.Type = "oneshot";
      script = ''
        if ${pkgs.jq}/bin/jq -e '.claimed == true' /var/lib/keystone-onboard/state.json >/dev/null 2>&1; then
          ${pkgs.shadow}/bin/usermod -L ks-bootstrap
          if test -L /etc/avahi/services/keystone.service; then
            ${pkgs.coreutils}/bin/rm /etc/avahi/services/keystone.service
          fi
          ${lib.optionalString cfg.rootBootstrap "${pkgs.shadow}/bin/usermod -L root"}
        fi
      '';
    };
    systemd.services.keystone-install = lib.mkIf cfg.live {
      description = "Durable approved Keystone OS installation";
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        UMask = "0077";
        ExecStart = "${worker}/bin/keystone-install-worker";
        StandardOutput = "append:/var/lib/keystone-onboard/installer.log";
        StandardError = "append:/var/lib/keystone-onboard/installer.log";
        TimeoutStartSec = "infinity";
      };
    };
  };
}
