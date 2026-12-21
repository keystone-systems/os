{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.keystone.security.fleetActivation;
  key = pkgs.writeText "fleet-verifier.pem" cfg.verifierPublicKey;
  # Reject both a reused signer name and the same public key under an alias.
  globalKeys =
    (config.nix.settings.trusted-public-keys or [ ])
    ++ (config.nix.settings.extra-trusted-public-keys or [ ]);
  separateSigner =
    fleet: global:
    let
      parts = lib.splitString ":" fleet;
      other = lib.splitString ":" global;
    in
    lib.head parts != lib.head other && lib.last parts != lib.last other;
  state = "/var/lib/ks-fleet";
  activate = pkgs.writeShellScript "ks-fleet-activate" ''
    set -eu
    export PATH=/run/current-system/sw/bin
    tmp=$(${pkgs.coreutils}/bin/mktemp)
    trap '${pkgs.coreutils}/bin/rm -f "$tmp"' EXIT
    ${pkgs.coreutils}/bin/timeout 5 ${pkgs.coreutils}/bin/head -c 16385 > "$tmp"
    if [ "$(${pkgs.coreutils}/bin/wc -c < "$tmp")" -gt 16384 ]; then
      echo "activation ticket exceeds 16 KiB limit" >&2
      exit 1
    fi
    ${pkgs.util-linux}/bin/flock -n ${state}/lock \
      ${pkgs.nodejs}/bin/node ${./scripts/fleet-activate.mjs} \
      ${
        lib.escapeShellArgs [
          config.networking.hostName
          cfg.mode
          (toString key)
          state
          cfg.cache
          (lib.concatStringsSep " " cfg.trustedPublicKeys)
        ]
      } < "$tmp"
  '';
in
{
  options.keystone.security.fleetActivation = {
    enable = lib.mkEnableOption "signed, forced-command fleet activation";
    mode = lib.mkOption {
      type = lib.types.enum [
        "boot"
        "switch"
      ];
      default = "boot";
    };
    cache = lib.mkOption { type = lib.types.strMatching "https://[^[:space:]]+"; };
    trustedPublicKeys = lib.mkOption {
      type = lib.types.listOf (
        lib.types.strMatching "[^[:space:]:]+:[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]="
      );
      description = "Dedicated Nix cache signing public keys trusted exclusively for fleet activation.";
    };
    ca = lib.mkOption {
      type = lib.types.strMatching "(ssh-ed25519|ssh-rsa) [A-Za-z0-9+/=]+";
      description = "Dedicated SSH CA public key without a comment.";
    };
    verifierPublicKey = lib.mkOption {
      type = lib.types.str;
      description = "PEM Ed25519 public key for activation tickets.";
    };
  };
  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = config.services.openssh.enable && config.security.sudo.enable;
        message = "Fleet activation requires SSH and sudo.";
      }
      {
        assertion = cfg.verifierPublicKey != "" && config.networking.hostName != "";
        message = "Fleet activation requires a verifier key and host identity.";
      }
      {
        assertion =
          cfg.trustedPublicKeys != [ ]
          && lib.all (fleet: lib.all (separateSigner fleet) globalKeys) cfg.trustedPublicKeys;
        message = "Fleet activation requires dedicated signing names and keys separate from global Nix trust.";
      }
      {
        assertion = config.keystone.os.ssh.trustedUserCaKeys == [ ];
        message = "Do not combine fleet activation with global SSH user CA trust.";
      }
    ];
    users.groups.ks-deploy = { };
    users.users.ks-deploy = {
      isSystemUser = true;
      group = "ks-deploy";
      shell = pkgs.bashInteractive;
      openssh.authorizedKeys.keys = [
        ''restrict,cert-authority,principals="ks-deploy-${config.networking.hostName}" ${cfg.ca}''
      ];
    };
    services.openssh.extraConfig = ''
      Match User ks-deploy
        AuthenticationMethods publickey
        ForceCommand /run/wrappers/bin/sudo -n -- ${activate}
        DisableForwarding yes
        PermitTTY no
        PermitUserRC no
        MaxSessions 1
      Match all
    '';
    security.sudo.extraRules = [
      {
        users = [ "ks-deploy" ];
        runAs = "root";
        commands = [
          {
            command = "${activate} \"\"";
            options = [ "NOPASSWD" ];
          }
        ];
      }
    ];
    systemd.tmpfiles.rules = [ "d ${state} 0700 root root -" ];
  };
}
