# Keystone Headscale DNS Import Module
#
# Adds DNS records to headscale's extra_records configuration.
#
# Usage on headscale host:
#   keystone.headscale = {
#     enable = true;
#     dnsRecords = [
#       { name = "photos.example.com"; value = "100.64.0.6"; }
#     ];
#   };
#
{
  lib,
  config,
  ...
}:
let
  cfg = config.keystone.headscale;
in
{
  options.keystone.headscale = {
    enable = lib.mkEnableOption "Headscale DNS integration";

    dnsRecords = lib.mkOption {
      type = lib.types.listOf (
        lib.types.submodule {
          options = {
            name = lib.mkOption { type = lib.types.str; };
            type = lib.mkOption {
              type = lib.types.str;
              default = "A";
            };
            value = lib.mkOption { type = lib.types.str; };
          };
        }
      );
      default = [ ];
      description = ''
        DNS records to add to headscale's extra_records.
        The consumer flake supplies the list; nothing generates it.
      '';
    };

    extraRecords = lib.mkOption {
      type = lib.types.listOf (
        lib.types.submodule {
          options = {
            name = lib.mkOption { type = lib.types.str; };
            type = lib.mkOption { type = lib.types.str; };
            value = lib.mkOption { type = lib.types.str; };
          };
        }
      );
      default = [ ];
      description = "Additional manual DNS records to include";
    };
  };

  config = lib.mkIf cfg.enable {
    # Add the records to the headscale configuration
    services.headscale.settings.dns.extra_records = cfg.dnsRecords ++ cfg.extraRecords;
  };
}
