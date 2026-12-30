# keystone.devices registers principals the fleet TRUSTS but never BUILDS:
# phones, tablets, and foreign-OS laptops. They are not keystone.hosts -- that
# registry is for NixOS machines, demands a Tailscale role, and feeds ks-fleet's
# deploy-target list, so a phone in it would be offered as a deploy target.
#
# The device generates its own identities and Nix never pushes configuration to
# it. Secure Enclave and StrongBox keys are non-exportable by construction, and a
# Syncthing device ID is derived from a device-local certificate. So every field
# here records *verified enrollment state* -- what the device has already
# presented. Downstream services can derive their enrollment from the registry.
#
# Remove or replace an entry when a device is revoked or re-enrolled. Consumers
# reconcile their own enrollment state from the registry.
{ config, lib, ... }:
let
  inherit (lib)
    attrValues
    concatMap
    filter
    hasInfix
    mapAttrs
    mkOption
    types
    ;

  cfg = config.keystone.devices;

  identitiesType = types.submodule {
    options = {
      ssh = mkOption {
        type = types.nullOr types.str;
        default = null;
        description = ''
          Public SSH key the device presents. Hardware-backed where the platform
          allows it (Secure Enclave on iOS, StrongBox/TEE on Android), which
          means it cannot be backed up or recreated -- a device reset produces a
          new key and this entry must be re-harvested.
        '';
        example = "ecdsa-sha2-nistp256 AAAAE2VjZHNh... alice@phone";
      };

      syncthing = mkOption {
        type = types.nullOr types.str;
        default = null;
        description = ''
          Syncthing device ID. Public, derived from the device's own certificate.
          Null means the device does not participate in Syncthing.
        '';
        example = "AAAAAAA-BBBBBBB-CCCCCCC-DDDDDDD-EEEEEEE-FFFFFFF-GGGGGGG-HHHHHHH";
      };

      tailscale.nodeName = mkOption {
        type = types.nullOr types.str;
        default = null;
        description = ''
          The name the device registered under with headscale, which is also its
          MagicDNS label. Recorded, never assigned -- headscale owns it.
        '';
        example = "alice-phone";
      };
    };
  };

  deviceType = types.submodule (
    { name, ... }:
    {
      options = {
        description = mkOption {
          type = types.str;
          default = "";
          description = "Human description. Model numbers belong here, not in the attribute name.";
          example = "Personal phone";
        };

        owner = mkOption {
          type = types.str;
          description = "Local principal this device belongs to. Must be a key of keystone.keys.";
          example = "alice";
        };

        platform = mkOption {
          type = types.enum [
            "ios"
            "android"
            "macos"
            "other"
          ];
          description = ''
            Platform, recorded as data. Trust rules MUST NOT branch on it --
            capability differences are expressed by the flags below instead, so
            that an Android and an iOS phone are the same kind of principal.
          '';
        };

        continuous = mkOption {
          type = types.bool;
          description = ''
            Whether the device can hold a background sync session. False on iOS,
            where no third-party app runs unbounded in the background, so it lags
            rather than converges. True on Android, which permits a real
            foreground service.
          '';
        };

        dialable = mkOption {
          type = types.bool;
          description = ''
            Whether peers may initiate connections to this device. False for
            anything that sleeps or roams: it must dial out instead, and
            consumers give it a dynamic address rather than a stable one.
          '';
        };

        identities = mkOption {
          type = identitiesType;
          default = { };
          description = "Public identities this device presents. Public halves only.";
        };

        syncthing.folders = mkOption {
          type = types.listOf types.str;
          default = [ ];
          description = ''
            Syncthing folder ids this device may join. Empty means it joins none,
            even when identities.syncthing is set.
          '';
          example = [ "personal-sync" ];
        };
      };

      config.description = lib.mkDefault name;
    }
  );

  # Ported from keystone.hardwareKeyRegistrations (ks.systems/os
  # modules/hardware-keys.nix). A registry of public identities must be unable to
  # hold a private one, and the build is the only place to enforce that.
  collectStrings =
    value:
    if builtins.isString value then
      [ value ]
    else if builtins.isList value then
      concatMap collectStrings value
    else if builtins.isAttrs value then
      concatMap collectStrings (attrValues value)
    else
      [ ];

  unsafeStrings = filter (
    value:
    hasInfix "AGE-PLUGIN-YUBIKEY-" value
    || hasInfix "AGE-SECRET-KEY-" value
    || hasInfix "PRIVATE KEY-----" value
  ) (collectStrings cfg);

  sshDevices = lib.filterAttrs (_: d: d.identities.ssh != null) cfg;
in
{
  options.keystone = {
    devices = mkOption {
      type = types.attrsOf deviceType;
      default = { };
      description = "Devices the fleet trusts but does not build.";
    };

    # The audit surface: what would actually stop trusting this device if its
    # entry were deleted. Revocation is the reason the registry exists, so it
    # should be readable rather than inferred.
    deviceProjection = mkOption {
      type = types.attrsOf (types.attrsOf (types.listOf types.str));
      readOnly = true;
      internal = true;
      default = mapAttrs (_: d: {
        authorizedKeys = lib.optional (d.identities.ssh != null) d.owner;
        syncthingFolders = lib.optionals (d.identities.syncthing != null) d.syncthing.folders;
        tailscaleNode = lib.optional (
          d.identities.tailscale.nodeName != null
        ) d.identities.tailscale.nodeName;
      }) cfg;
      description = "Derived map of device to the consumers it feeds.";
    };
  };

  config = {
    assertions = [
      {
        assertion = unsafeStrings == [ ];
        message = ''
          keystone.devices contains what looks like private key material.
          Only public identities belong in this registry.
        '';
      }
    ];

    # Fan out into the existing key registry rather than a parallel one, so the
    # established consumer keeps working untouched: keystone.keys.<user>.allKeys
    # already feeds users.users.<user>.openssh.authorizedKeys.keys.
    keystone.keys = lib.zipAttrsWith (_: lib.mkMerge) (
      lib.mapAttrsToList (name: d: {
        ${d.owner}.hosts.${name}.publicKey = d.identities.ssh;
      }) sshDevices
    );
  };
}
