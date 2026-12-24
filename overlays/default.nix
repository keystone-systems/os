# Overlay that provides keystone packages.
# Receives flake inputs as arguments so that paths and flake references resolve
# correctly when a consumer flake applies the overlay.
{
  self,
  crane,
  browser-previews,
  ghostty,
  yazi,
}:
let
  # Paths must be captured in `let` BEFORE the overlay function, otherwise they
  # get evaluated in the wrong context when the overlay is applied by a consumer flake
  ks-src = ../packages/ks;
  browser-previews-flake = browser-previews;
  ghostty-flake = ghostty;
  yazi-flake = yazi;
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
    # Desktop tools from flake inputs
    yazi = yazi-flake.packages.${system}.default;
  }
  // final.lib.optionalAttrs final.stdenv.hostPlatform.isLinux {
    # ghostty only has .default for Linux systems
    ghostty = ghostty-flake.packages.${system}.default;
  };
  # Top-level overrides so programs.ghostty/yazi use flake versions
  yazi = yazi-flake.packages.${system}.default;
}
// prev.lib.optionalAttrs prev.stdenv.hostPlatform.isLinux {
  ghostty = ghostty-flake.packages.${prev.stdenv.hostPlatform.system}.default;
}
