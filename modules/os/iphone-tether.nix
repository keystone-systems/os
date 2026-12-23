# Keystone OS iPhone Tether Module
#
# Enables iOS USB tethering/hotspot support via libimobiledevice and usbmuxd.
# This allows using an iPhone's cellular connection over USB.
#
{
  lib,
  config,
  pkgs,
  ...
}:
with lib;
let
  osCfg = config.keystone.os;
  cfg = osCfg.iphoneTether;
in
{
  config = mkMerge [
    (mkIf osCfg.enable {
      assertions = [
        {
          assertion = !cfg.enable || osCfg.apple.enable;
          message = "keystone.os.iphoneTether.enable requires keystone.os.apple.enable = true.";
        }
      ];
    })
    (mkIf (osCfg.enable && osCfg.apple.enable && cfg.enable) {
      # iPhone USB tethering support
      environment.systemPackages = [
        pkgs.libimobiledevice
      ];

      # USB multiplexer daemon needed for iOS device communication
      services.usbmuxd.enable = true;
    })
  ];
}
