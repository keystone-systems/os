{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.keystone.security.remoteAdministration;
  commands = builtins.filter (
    c: builtins.elem c.name cfg.actions
  ) config.keystone.security.privilegedApproval.commands;
  # NixOS requires ELF executables as security.wrappers targets.
  dispatcher = pkgs.runCommand "keystone-admin" { nativeBuildInputs = [ pkgs.makeBinaryWrapper ]; } ''
    mkdir -p "$out/bin"
    makeBinaryWrapper "${pkgs.python3}/bin/python3" "$out/bin/keystone-admin" \
      --add-flags "-I ${./scripts/remote-admin.py} --config /etc/keystone/remote-administration.json"
  '';
  actions = map (c: {
    id = c.name;
    name = c.displayName;
    inherit (c) reason argv;
    systemdUnit = cfg.durableJobs.${c.name} or null;
    wrapper = toString (
      pkgs.writeShellScript "keystone-admin-${c.name}" ''
        exec ${dispatcher}/bin/keystone-admin --root-action ${lib.escapeShellArg c.name}
      ''
    );
  }) commands;
  deviceDispatcher = pkgs.writeShellScript "keystone-device-management" ''
    exec ${dispatcher}/bin/keystone-admin --device-management
  '';
  credentials = lib.mapAttrs (name: c: {
    username = "ks-admin-${name}";
    inherit (c)
      publicKey
      description
      canEnroll
      enrollmentTarget
      ;
  }) cfg.credentials;
  policy = {
    inherit credentials actions;
    allowSoftwareDebug = cfg.allowSoftwareDebug;
    installerDispatcher = cfg.installerDispatcher;
    deviceDispatcher = toString deviceDispatcher;
    hostKeyFile = toString cfg.hostKeyFile;
    stateDirectory = "/var/lib/keystone-admin";
    systemctl = "${pkgs.systemd}/bin/systemctl";
    sudo = "/run/wrappers/bin/sudo";
    sshKeygen = "${pkgs.openssh}/bin/ssh-keygen";
    pkill = "${pkgs.procps}/bin/pkill";
  };
  matchBlocks = lib.concatStringsSep "\n" (
    lib.mapAttrsToList (name: c: ''
      Match User ${c.username}
        AuthenticationMethods publickey
        PasswordAuthentication no
        KbdInteractiveAuthentication no
        AuthorizedKeysFile none
        AuthorizedKeysCommand /run/wrappers/bin/keystone-authorized-keys --authorized-keys %u
        AuthorizedKeysCommandUser root
        ForceCommand ${dispatcher}/bin/keystone-admin --credential ${name}
        DisableForwarding yes
        PermitTTY no
        PermitUserRC no
        MaxSessions 1
      Match all
    '') credentials
  );
in
{
  options.keystone.security.remoteAdministration = {
    enable = lib.mkEnableOption "hardware-key SSH administration";
    installerDispatcher = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "Fixed root installer dispatcher; only the installer module enables this.";
    };
    allowSoftwareDebug = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Permit explicitly reported software-debug enrollment on experimental hosts only; key provenance metadata is not attestation.";
    };
    hostKeyFile = lib.mkOption {
      type = lib.types.path;
      default = /etc/ssh/ssh_host_ed25519_key.pub;
      description = "Public SSH host identity used to bind device enrollment to this host.";
    };
    actions = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Names from privilegedApproval.commands exposed to enrolled remote administrators.";
    };
    durableJobs = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      description = "Action name to predefined systemd unit; its command must start that exact template.";
    };
    credentials = lib.mkOption {
      default = { };
      description = "Independent administration credential slots; never added to normal user/root SSH key aggregates.";
      type = lib.types.attrsOf (
        lib.types.submodule {
          options = {
            canEnroll = lib.mkOption {
              type = lib.types.bool;
              default = false;
              description = "May approve additional devices in host-declared enrollment slots.";
            };
            enrollmentTarget = lib.mkOption {
              type = lib.types.bool;
              default = false;
              description = "An empty runtime slot may receive a new device key through approved SSH enrollment.";
            };
            publicKey = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              description = "OpenSSH public key; null allows administrator enrollment into private persistent state.";
            };
            description = lib.mkOption {
              type = lib.types.str;
              default = "";
            };
          };
        }
      );
    };
  };
  config = lib.mkMerge [
    (lib.mkIf cfg.enable {
      assertions = [
        {
          assertion =
            !cfg.allowSoftwareDebug
            || (config.keystone.experimental or false)
            || (config.keystone.installer.remote.experimental or false);
          message = "Software-debug device enrollment requires an explicitly experimental host or installer.";
        }
        {
          assertion = lib.all (name: builtins.any (c: c.name == name) commands) cfg.actions;
          message = "Every remote action must reference a declared privilegedApproval command.";
        }
        {
          assertion = lib.all (name: builtins.match "[a-z][a-z0-9-]{0,19}" name != null) (
            builtins.attrNames credentials
          );
          message = "Remote administration credential names must be short lowercase account-safe names.";
        }
        {
          assertion = lib.all (
            c:
            c.match == "exact"
            && c.runAs == "root"
            && c.argv != [ ]
            && lib.hasPrefix "/nix/store/" (builtins.head c.argv)
            && builtins.match "[a-z][a-z0-9-]{0,49}" c.name != null
          ) commands;
          message = "Remote actions must use unique safe names, root execution, exact argv and immutable Nix store executables.";
        }
        {
          assertion = lib.all (
            a:
            a.systemdUnit == null
            || (
              builtins.match "[a-zA-Z0-9_-]+@[.]service" a.systemdUnit != null
              &&
                a.argv == [
                  "${pkgs.systemd}/bin/systemctl"
                  "start"
                  "--no-block"
                  a.systemdUnit
                ]
            )
          ) actions;
          message = "Durable actions must start a predefined service template using the fixed systemctl argv.";
        }
      ];
      services.openssh.enable = true;
      services.openssh.settings.PermitUserEnvironment = false;
      services.openssh.settings.ExposeAuthInfo = true;
      services.openssh.settings.LogLevel = lib.mkDefault "VERBOSE";
      services.openssh.extraConfig = matchBlocks;
      users.groups.keystone-admin = { };
      users.users = lib.mapAttrs' (
        name: c:
        lib.nameValuePair c.username {
          isSystemUser = true;
          group = "keystone-admin";
          home = "/var/empty";
          createHome = false;
          shell = pkgs.bashInteractive;
          hashedPassword = "!";
        }
      ) credentials;
      # OpenSSH rejects AuthorizedKeysCommand paths beneath group-writable store
      # ancestors. Use NixOS's root-owned wrapper location, without setuid.
      security.wrappers.keystone-authorized-keys = {
        source = "${dispatcher}/bin/keystone-admin";
        owner = "root";
        group = "root";
        permissions = "u+rx,g+rx,o+rx";
      };
      security.sudo.extraRules =
        (lib.optional (actions != [ ] && credentials != { }) {
          users = map (c: c.username) (builtins.attrValues credentials);
          runAs = "root";
          commands = map (a: {
            command = "${a.wrapper} \"\"";
            options = [ "NOPASSWD" ];
          }) actions;
        })
        ++ (lib.optional (credentials != { }) {
          users = map (c: c.username) (builtins.attrValues credentials);
          runAs = "root";
          commands = [
            {
              command = "${deviceDispatcher} \"\"";
              options = [ "NOPASSWD" ];
            }
          ];
        });
      environment.etc."keystone/remote-administration.json".text = builtins.toJSON policy;
      environment.systemPackages = [ dispatcher ];
      systemd.services = lib.mapAttrs' (
        _: unit:
        lib.nameValuePair (lib.removeSuffix ".service" unit) {
          serviceConfig.RemainAfterExit = lib.mkDefault true;
        }
      ) cfg.durableJobs;
      systemd.tmpfiles.rules = [ "d /var/lib/keystone-admin 0700 root root -" ];
    })
    {
      # Revoke sessions before users are removed (afterwards their names no
      # longer resolve to UIDs). Record the new declaration after user creation.
      system.activationScripts.users.deps = [ "keystoneRemoteAdminRevoke" ];
      system.activationScripts.keystoneRemoteAdminRevoke.text =
        let
          current = builtins.toJSON (
            lib.mapAttrs' (_: c: lib.nameValuePair c.username c.publicKey) (
              if cfg.enable then credentials else { }
            )
          );
        in
        ''
          ${pkgs.python3}/bin/python3 -I - <<'PY'
          import json, pathlib, subprocess
          p=pathlib.Path('/var/lib/keystone-admin/accounts.json')
          previous=json.loads(p.read_text()) if p.exists() else {}
          if isinstance(previous,list): previous={u:None for u in previous}
          current=json.loads(${builtins.toJSON current})
          for user in previous:
              if user in current and previous[user]==current[user]: continue
              subprocess.run(['${pkgs.procps}/bin/pkill','-KILL','-u',user],check=False)
          PY
        '';
      system.activationScripts.keystoneRemoteAdmin = {
        deps = [ "users" ];
        text =
          let
            current = builtins.toJSON (
              lib.mapAttrs' (_: c: lib.nameValuePair c.username c.publicKey) (
                if cfg.enable then credentials else { }
              )
            );
          in
          ''
            ${pkgs.python3}/bin/python3 -I - <<'PY'
            import json, pathlib
            p=pathlib.Path('/var/lib/keystone-admin/accounts.json')
            current=${builtins.toJSON current}
            if p.exists() or json.loads(current):
                p.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
                p.write_text(current); p.chmod(0o600)
            PY
          '';
      };
    }
  ];
}
