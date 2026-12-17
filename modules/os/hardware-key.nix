# Keystone OS Hardware Key Module
#
# Enables FIDO2/YubiKey integration for system authentication.
# Provides support for:
# - GPG/SSH agent with hardware key support
# - age-plugin-yubikey for sops secrets
#
# Hardware key SSH public keys and age identities are declared in
# keystone.keys.<user>.hardwareKeys — this module only handles
# hardware enablement (pcscd, udev, GPG agent) and rootKeys wiring.
#
{
  lib,
  config,
  pkgs,
  ...
}:
with lib;
let
  cfg = config.keystone.hardwareKey;
  keysCfg = config.keystone.keys;
  hwKeyRef = import ../../lib/hardware-key-ref.nix { inherit lib; };
in
{
  options.keystone.hardwareKey = {
    enable = mkEnableOption "Hardware key (FIDO2/YubiKey) system integration";

    rootKeys = mkOption {
      type = types.listOf types.str;
      default = [ ];
      description = ''
        References to hardware keys (format: "username/keyname") whose SSH
        public keys should be added to root's authorized_keys. Keys are
        looked up from keystone.keys.<username>.hardwareKeys.<keyname>.
      '';
      example = [
        "ncrmro/yubi-black"
        "ncrmro/yubi-green"
      ];
    };

    gpgAgent = {
      enable = mkOption {
        type = types.bool;
        default = true;
        description = "Enable GPG agent with SSH support for hardware key authentication";
      };

      enableSSHSupport = mkOption {
        type = types.bool;
        default = true;
        description = "Enable SSH support through GPG agent (use hardware key for SSH)";
      };
    };
  };

  config = mkIf cfg.enable {
    # Validate rootKeys references resolve in keystone.keys
    assertions = map (hwKeyRef.validateRef keysCfg) cfg.rootKeys;

    # Wire hardware key SSH keys into root's authorized_keys
    users.users.root.openssh.authorizedKeys.keys = map (hwKeyRef.resolvePublicKey keysCfg) cfg.rootKeys;

    # Enable smart card daemon for hardware key communication
    services.pcscd.enable = true;

    # Enable udev rules for YubiKey
    hardware.gpgSmartcards.enable = true;

    # Required packages for hardware key management
    environment.systemPackages = with pkgs; [
      yubikey-manager # ykman CLI for YubiKey configuration
      age-plugin-yubikey # age encryption with YubiKey (for sops)
      pam_u2f # PAM module for FIDO2 authentication
      yubico-piv-tool # PIV operations
      yubikey-personalization # Personalization tools
    ];

    # GPG agent with optional SSH support
    programs.gnupg.agent = mkIf cfg.gpgAgent.enable {
      enable = true;
      enableSSHSupport = cfg.gpgAgent.enableSSHSupport;
    };
  };
}
