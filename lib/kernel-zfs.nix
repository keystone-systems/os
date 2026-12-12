# One release pair for the fleet and its digital twins. Keep nixpkgs pinned.
# linux_latest is only the base for the override: nixpkgs removes numbered
# kernel attributes at end of life, while the version and source are set here.
{ pkgs }:
let
  kernel = pkgs.linux_latest.override {
    argsOverride = {
      version = "7.2.8";
      modDirVersion = "7.2.8";
      extraMeta.branch = "7.2";
      src = pkgs.fetchurl {
        url = "https://cdn.kernel.org/pub/linux/kernel/v7.x/linux-7.2.8.tar.xz";
        hash = "sha256-EujVqXPRrXxaXGmILkAisTHtcV23AD/c12Dd+MPlGUE=";
      };
    };
  };
  mkZfs =
    args:
    pkgs.callPackage (pkgs.path + "/pkgs/os-specific/linux/zfs/generic.nix") args {
      version = "2.4.4";
      hash = "sha256-ZgfHTPsNoeDq6GKP4Xiti7Keis3vIZLDaTGQjgCItIc=";
      kernelModuleAttribute = "zfs_2_4";
      kernelMinSupportedMajorMinor = "4.18";
      kernelMaxSupportedMajorMinor = "7.2";
      tests = { };
    };
in
{
  zfs = mkZfs { configFile = "user"; };
  kernelPackages = (pkgs.linuxPackagesFor kernel).extend (
    final: _previous: {
      zfs_2_4 = mkZfs {
        kernel = final.kernel;
        configFile = "kernel";
        # Carries the module signing rule. Without it the modules have no
        # certificates and the kernel module tree does not build.
        inherit (final) kernelModuleMakeFlags;
      };
    }
  );
}
