{
  description = "Keystone release automation and NAS digital twin";
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/0968519e14f7aa7d3e9b389682bd74d2b51c8ce8";
  outputs =
    { self, nixpkgs }:
    let
      system = "x86_64-linux";
      pkgs = import nixpkgs { inherit system; };
      makeNas =
        release:
        nixpkgs.lib.nixosSystem {
          inherit system;
          modules = [
            ../../modules/os/nas-experimental/profile.nix
            ./nas/virtual-hardware.nix
            {
              networking.hostName = "nas-twin";
              networking.hostId = "4b535453";
              system.configurationRevision = release;
              environment.etc."keystone-release".text = release + "\n";
            }
          ];
        };
      nasA = makeNas "release-a";
      nasB = makeNas "release-b";
      nasC = makeNas "release-c";
    in
    {
      nixosModules.nas = import ../../modules/os/nas-experimental/profile.nix;
      nixosConfigurations = {
        nas-a = nasA;
        nas-b = nasB;
        nas-c = nasC;
      };
      packages.${system} = {
        nas-image = import (nixpkgs + "/nixos/lib/make-disk-image.nix") {
          inherit pkgs;
          inherit (nixpkgs) lib;
          config = nasA.config;
          format = "qcow2";
          partitionTableType = "efi";
          diskSize = 16384;
          bootSize = "512M";
          name = "keystone-nas-twin";
        };
        firmware = pkgs.OVMF.fd;
        nas-a = nasA.config.system.build.toplevel;
        nas-b = nasB.config.system.build.toplevel;
        nas-c = nasC.config.system.build.toplevel;
      };
      checks.${system} = {
        nas = pkgs.testers.nixosTest {
          name = "keystone-nas-profile";
          nodes.nas = { lib, ... }: {
            imports = [ ../../modules/os/nas-experimental/profile.nix ];
            virtualisation.memorySize = 4096;
            virtualisation.cores = 2;
            virtualisation.emptyDiskImages = [ 2048 ];
            keystone.nas.dataDevice = "/dev/vdb";
            services.k3s.enable = lib.mkForce false;
            networking.hostId = "4b535454";
          };
          testScript = ''
            nas.start(allow_reboot=True)
            nas.wait_for_unit("multi-user.target")
            nas.wait_for_unit("keystone-nas-storage.service")
            nas.succeed("zpool status rpool")
            nas.succeed("zfs get -H -o value compression rpool/apps | grep -Fx zstd")
            nas.succeed("echo persistent > /srv/keystone/apps/probe")
            nas.reboot()
            nas.wait_for_unit("keystone-nas-storage.service")
            nas.succeed("grep -Fx persistent /srv/keystone/apps/probe")
          '';
        };
        updater =
          pkgs.runCommand "keystone-updater-tests"
            {
              nativeBuildInputs = [ (pkgs.python3.withPackages (p: [ p.cryptography ])) ];
            }
            ''
              cp ${../../modules/os/nas-experimental/update.py} update.py
              cp ${./nas/test_update.py} test_update.py
              python3 -m unittest -v test_update
              touch $out
            '';
      };
      devShells.${system} = {
        ci = pkgs.mkShell {
          packages = [
            pkgs.nodejs
            pkgs.corepack
          ];
        };
        default = pkgs.mkShell {
          packages = with pkgs; [
            nodejs
            corepack
            qemu
            openssh
            jq
            kubectl
            fluxcd
            nixfmt-rfc-style
            shellcheck
          ];
        };
      };
    };
}
