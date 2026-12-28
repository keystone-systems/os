# 2026-12-28: Out-of-band Home Manager layer and airgap multi-user prebake

- Decoupled `nixosModules.operating-system` from embedded `home-manager.nixosModules.home-manager` so NixOS rebuilds no longer evaluate user Home Manager configurations.
- Added `modules/os/home-manager.nix` and `modules/os/scripts/ks-home-apply.sh` implementing a declared per-user out-of-band Home Manager contract (`keystone.os.users.<name>.home.{enable,flake,offline,stateVersion,backupFileExtension}`) reconciled by `ks-home-apply@<user>.service` on first boot and on demand.
- Defaulted user flakes strictly to upstream `ks-desktop` (desktop hosts) or `ks-terminal` (headless hosts), keeping personal dotfiles flakes as per-user overrides.
- Added `keystone.os.homeManager.airgap.{enable,includeDesktop}` and offline ISO `isoImage.storeContents` prebaking of the pinned `ks/desktop` + `ks/terminal` flake sources, core inputs (`nixpkgs`, `home-manager`), local `nix.registry` entries, pure store-path product evaluator (`/etc/keystone/home/eval-product.nix`), and username-independent shared package closures so brand-new users can evaluate and activate completely offline.
- Added `tests/module/out-of-band-home.nix` verifying HM-free OS+desktop evaluation, upstream defaults, per-user overrides, systemd ordering, local flake registry pinning, and offline multi-user evaluation for arbitrary new usernames.
