# One bay of a mirrored pool fails, the host reboots on the other bay, and a
# blank replacement drive resilvers.
#
# Runs on every node whose host declares `pool` as a mirror. Files written
# under `canaryDir`, which must be on that pool, before the failure and while
# degraded must read back unchanged at each step.
#
# Not covered: the boot loader. The test VM boots its kernel directly, so this
# does not show that the surviving bay carries a bootable ESP.
{
  pool ? "rpool",
  canaryDir ? "/var/lib",
}:
{
  name = "zfs-bay-failure";
  requires = [ ];
  requiresSuites = [ "zfs-root" ];
  testScript =
    {
      fleetContext,
      nodes,
      lib,
      ...
    }:
    let
      mirrorNodes = builtins.filter (
        n: (nodes.${n}.disko.devices.zpool.${pool}.mode or "") == "mirror"
      ) fleetContext.nodeNames;
    in
    if mirrorNodes == [ ] then
      throw "suite 'zfs-bay-failure': fleet '${fleetContext.name}' has no node with a mirrored pool '${pool}'"
    else
      ''
        ks_pool = ${builtins.toJSON pool}
        ks_canary_dir = ${builtins.toJSON canaryDir}

        def ks_pool_health(host):
            return host.succeed(f"zpool list -H -o health {ks_pool}").strip()

        def ks_pool_leaves(host, flag):
            """Leaf vdevs of the pool in config order, as (name, state)."""
            leaves = []
            for line in host.succeed(f"zpool status {flag} {ks_pool}").splitlines():
                parts = line.split()
                # Leaves sit two levels under the pool: pool, mirror, leaf.
                if len(parts) >= 2 and line.startswith("\t    ") and not line.startswith("\t     "):
                    leaves.append((parts[0], parts[1]))
            return leaves

        def ks_assert_canaries(host, sums):
            for path, expected in sums.items():
                actual = host.succeed(f"sha256sum {path}").split()[0]
                assert actual == expected, f"{path} changed: {actual} != {expected}"

        def ks_write_canary(host, path):
            host.succeed(f"head -c 33554432 /dev/urandom > {path} && sync")
            return host.succeed(f"sha256sum {path}").split()[0]

        for node_name in json.loads(${builtins.toJSON (builtins.toJSON mirrorNodes)}):
            host = KS_HOSTS[node_name]
            role = KS_FLEET["nodes"][node_name]["role"]
            sums: dict[str, str] = {}

            with ks_phase("mirror_healthy", role=role, node=node_name):
                assert "mirror-0" in host.succeed(f"zpool status {ks_pool}"), f"{ks_pool} is not a mirror"
                by_path = ks_pool_leaves(host, "-P")
                by_guid = ks_pool_leaves(host, "-g")
                assert len(by_path) == 2 and len(by_guid) == 2, f"expected two bays: {by_path}"
                assert all(state == "ONLINE" for _, state in by_path), by_path
                assert ks_pool_health(host) == "ONLINE"
                canary_fs = host.succeed(f"findmnt -n -o SOURCE,FSTYPE -T {ks_canary_dir}").split()
                assert canary_fs[0].split("/")[0] == ks_pool and canary_fs[1] == "zfs", canary_fs
                healthy_canary = f"{ks_canary_dir}/bay-canary-healthy"
                sums[healthy_canary] = ks_write_canary(host, healthy_canary)

            # The second bay fails. Its partition path is /dev/vdX1.
            failed_part = by_path[1][0]
            failed_guid = by_guid[1][0]
            failed_disk = failed_part.rstrip("0123456789")
            assert failed_disk != failed_part and failed_guid.isdigit(), (failed_part, failed_guid)

            with ks_phase("bay_failed", role=role, node=node_name):
                host.succeed(f"zpool offline {ks_pool} {failed_guid}")
                # A pulled drive is gone: erase every ZFS label and the
                # partition table so nothing of the old member remains.
                host.succeed(
                    f"wipefs -a {failed_part} >/dev/null",
                    f"wipefs -a {failed_disk} >/dev/null",
                    f"dd if=/dev/zero of={failed_disk} bs=1M count=16 conv=fsync status=none",
                    f"sectors=$(blockdev --getsz {failed_disk}) && dd if=/dev/zero of={failed_disk}"
                    " bs=512 seek=$((sectors - 65536)) count=65536 conv=fsync status=none",
                    "udevadm settle",
                )
                assert ks_pool_health(host) == "DEGRADED", ks_pool_health(host)
                host.fail(f"zpool status -x {ks_pool} | grep -F 'is healthy'")
                ks_assert_canaries(host, sums)
                degraded_canary = f"{ks_canary_dir}/bay-canary-degraded"
                sums[degraded_canary] = ks_write_canary(host, degraded_canary)

            with ks_phase("boot_on_one_bay", role=role, node=node_name):
                host.shutdown()
                host.start()
                host.wait_for_unit("multi-user.target")
                root = host.succeed("findmnt -n -o SOURCE,FSTYPE /").split()
                assert root == ["rpool/crypt/system", "zfs"], root
                assert ks_pool_health(host) == "DEGRADED", ks_pool_health(host)
                ks_assert_canaries(host, sums)

            with ks_phase("bay_replaced", role=role, node=node_name):
                host.succeed(f"zpool replace -f {ks_pool} {failed_guid} {failed_disk}")
                host.succeed(f"zpool wait -t resilver {ks_pool}", timeout=900)
                host.wait_until_succeeds(
                    f"test \"$(zpool list -H -o health {ks_pool})\" = ONLINE", timeout=300
                )
                host.succeed(f"zpool scrub -w {ks_pool}", timeout=900)
                status = host.succeed(f"zpool status {ks_pool}")
                assert "errors: No known data errors" in status, status
                leaves = ks_pool_leaves(host, "-P")
                assert len(leaves) == 2 and all(state == "ONLINE" for _, state in leaves), leaves
                host.succeed(
                    f"zpool status -x {ks_pool} | grep -Fx \"pool '{ks_pool}' is healthy\""
                )
                ks_assert_canaries(host, sums)
      '';
}
