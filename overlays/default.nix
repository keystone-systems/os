# Overlay that provides keystone packages.
# Receives flake inputs as arguments so that paths and flake references resolve
# correctly when a consumer flake applies the overlay.
{
  self,
  crane,
  browser-previews,
}:
let
  # Paths must be captured in `let` BEFORE the overlay function, otherwise they
  # get evaluated in the wrong context when the overlay is applied by a consumer flake
  ks-src = ../packages/ks;
  browser-previews-flake = browser-previews;
in
final: prev:
let
  system = final.stdenv.hostPlatform.system;
in
{
  # Expose crane library for Rust package builds — auto-resolved by callPackage
  craneLib = crane.mkLib final;

  keystone = {
    ks = final.callPackage ks-src { };
    # hyprpolkitagent and write-polkit-theme moved to ks.systems/desktop;
    # flake.nix's alias overlay re-exports them as pkgs.keystone.* from
    # final.keystone-desktop.* for name stability.
    # Browsers from browser-previews
    google-chrome = browser-previews-flake.packages.${system}.google-chrome;
    # Name-stability aliases for stock nixpkgs desktop tools
    yazi = prev.yazi;
  }
  // final.lib.optionalAttrs final.stdenv.hostPlatform.isLinux {
    ghostty = prev.ghostty;
  };
}
