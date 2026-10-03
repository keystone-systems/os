# Deployment checks run the same immutable installer as Home Manager activation.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  users =
    lib.mapAttrsToList
      (name: home: {
        inherit name;
        liveCheckout = home.keystone.terminal.dotfiles.repoPath;
        homeDirectory = home.home.homeDirectory;
        packages = home.keystone.terminal.dotfiles.packages;
        bootstrap = home.keystone.terminal.dotfiles.bootstrap.enable;
        bootstrapTemplate = home.keystone.terminal.dotfiles.bootstrap.template;
        check = "${home.keystone.terminal.dotfiles.checkPackage}/bin/keystone-check-dotfiles";
      })
      (
        lib.filterAttrs (
          _: home:
          (home.keystone.terminal.enable or false) && (home.keystone.terminal.dotfiles.enable or false)
        ) (config.home-manager.users or { })
      );
  manifest = pkgs.writeText "dotfiles-preflight.json" (builtins.toJSON { inherit users; });
  preflight = pkgs.writeShellApplication {
    name = "ks-dotfiles-preflight";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.jq
      pkgs.util-linux
    ];
    text = ''
      export KS_DOTFILES_PREFLIGHT_MANIFEST=${lib.escapeShellArg manifest}
      ${builtins.readFile ./dotfiles-preflight.sh}
    '';
  };
  testGuard = pkgs.writeShellApplication {
    name = "ks-dotfiles-test-guard";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.findutils
      pkgs.jq
      pkgs.systemd
    ];
    text = ''
      export KS_DOTFILES_GUARD_MANIFEST=${lib.escapeShellArg manifest}
      ${builtins.readFile ./dotfiles-test-guard.sh}
    '';
  };
in
{
  config = lib.mkIf config.keystone.os.enable {
    environment.systemPackages = [
      preflight
      testGuard
    ];
    system.build.dotfilesPreflight = preflight;
    system.build.dotfilesTestGuard = testGuard;
    system.extraDependencies = [
      manifest
      preflight
      testGuard
    ];
  };
}
