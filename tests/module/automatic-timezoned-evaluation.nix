{
  pkgs,
  lib,
  self,
}:
let
  laptop = self.inputs.nixpkgs.lib.nixosSystem {
    system = pkgs.stdenv.hostPlatform.system;
    modules = [
      self.nixosModules.operating-system
      {
        system.stateVersion = "25.05";
        keystone.os = {
          enable = true;
          hostKind = "laptop";
          storage.enable = false;
        };
        services.desktopManager.gnome.enable = true;
        services.automatic-timezoned.enable = true;
      }
    ];
  };
  config = laptop.config;
  optedOut =
    (laptop.extendModules {
      modules = [ { services.automatic-timezoned.enable = lib.mkForce false; } ];
    }).config;

  serviceConfig = config.systemd.services.automatic-timezoned.serviceConfig;
  geoclueConf = pkgs.writeText "geoclue.conf" config.environment.etc."geoclue/geoclue.conf".text;
in
assert lib.assertMsg (
  !config.services.geoclue2.enableDemoAgent
) "GNOME must disable the session demo agent";
assert lib.assertMsg (
  !(optedOut.systemd.services ? automatic-timezoned)
  && !(builtins.elem "geoclue-demo-agent" optedOut.services.geoclue2.whitelistedAgents)
) "Disabling automatic-timezoned must remove the system unit and its agent whitelist entry";
pkgs.runCommand "automatic-timezoned-evaluation"
  {
    restart = serviceConfig.Restart or "";
    restartSec = serviceConfig.RestartSec or "";
  }
  ''
    whitelist=$(awk '/^\[/{agent = ($0 == "[agent]")} agent && /^whitelist=/{sub(/^whitelist=/, ""); print}' ${geoclueConf})
    for desktop_id in geoclue-demo-agent gnome-shell io.elementary.desktop.agent-geoclue2; do
      case ";$whitelist;" in
        *";$desktop_id;"*) ;;
        *)
          echo "Missing $desktop_id in GeoClue agent whitelist: $whitelist" >&2
          exit 1
          ;;
      esac
    done

    if [ "$restart" != on-failure ] || [ "$restartSec" != 30s ]; then
      echo "Unexpected automatic-timezoned restart settings: Restart=$restart RestartSec=$restartSec" >&2
      exit 1
    fi

    touch "$out"
  ''
