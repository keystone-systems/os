{ pkgs, ks }:
let
  fixture = pkgs.runCommand "software-piv" { } ''
    mkdir -p "$out"
    cp ${./software_piv.py} "$out/software_piv.py"
  '';
  python = pkgs.python3.withPackages (ps: [
    pkgs.yubikey-manager
    ps.cryptography
  ]);
in
pkgs.testers.runNixOSTest {
  name = "ks-root-ca";
  nodes.machine = {
    users.users.operator = {
      isNormalUser = true;
      extraGroups = [ "wheel" ];
    };
    security.sudo.wheelNeedsPassword = false;
    environment.etc."ks-ceremony-vm".text = "VM only";
    environment.etc."keystone/admin-username".text = "Fixture\n";
    environment.etc."keystone/root-ca-devices.json".text = builtins.toJSON {
      primary = builtins.hashString "sha256" "100";
      recovery = builtins.hashString "sha256" "200";
    };
    environment.systemPackages = [
      ks
      pkgs.nftables
      pkgs.iproute2
      pkgs.iputils
      pkgs.util-linux
    ];
    virtualisation.memorySize = 1536;
  };
  testScript = ''
    from datetime import timedelta
    machine.start()
    machine.wait_for_unit("multi-user.target")
    machine.succeed("ks secrets init-root-ca --help | grep 'Full offline guide'")
    machine.succeed("ip netns add peer; ip link add v0 type veth peer name v1 netns peer")
    machine.succeed("ip addr add 192.0.2.1/30 dev v0; ip link set v0 up; ip -n peer addr add 192.0.2.2/30 dev v1; ip -n peer link set v1 up")
    machine.succeed("ip -6 addr add fd00::1/64 dev v0 nodad; ip -n peer -6 addr add fd00::2/64 dev v1 nodad")
    machine.succeed("nft add table inet preserved")
    print(machine.succeed("sudo -u operator -H script -qec '${python}/bin/python3 ${./root-ca-guest.py} ${ks}/lib/ks/root_ca.py ${fixture}' /dev/null", timeout=timedelta(seconds=150)))
    machine.succeed("nft list table inet preserved")
    machine.fail("nft list tables | grep ks_root_")
  '';
}
