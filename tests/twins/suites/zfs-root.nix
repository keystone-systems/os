# Keystone ZFS root dataset & pool health verification suite.
{
  name = "zfs-root";
  requires = [ ];
  testScript =
    { ... }:
    ''
      with ks_phase("zfs_ready"):
          for node_name, info in KS_FLEET["nodes"].items():
              host = KS_HOSTS[node_name]
              if info["useZfsRoot"]:
                  for mountpoint, dataset in (
                      ("/", "rpool/crypt/system"),
                      ("/var", "rpool/crypt/system/var"),
                  ):
                      source = host.succeed(f"findmnt -n -o SOURCE,FSTYPE {mountpoint}").split()
                      assert source == [dataset, "zfs"], f"{node_name}: {source}"
                  host.succeed("zpool status -x rpool | grep -Fx \"pool 'rpool' is healthy\"")
              elif info["role"] == "client":
                  fstype = host.succeed("findmnt -n -o FSTYPE /").strip()
                  assert fstype != "zfs", f"client {node_name} unexpectedly used zfs root"
    '';
}
