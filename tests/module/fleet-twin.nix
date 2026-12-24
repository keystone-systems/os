# Tier-0 evaluation tests for `lib.mkFleetTwin` and `tests/fixtures/fleet`.
#
# Verifies role validation, suite ordering (`requiresSuites`), nodeNumber
# collision detection, hyphenated node names, manifest structure, `withSuites`,
# and real host-builder + `lib.mkTwin` Disko remapping without booting QEMU.
{
  pkgs,
  lib,
  self,
}:
let
  fixture = import ../fixtures/fleet { inherit pkgs lib self; };
  suites = import ../twins/suites;
  standardFleet = import ../twins/standard-fleet.nix { inherit pkgs lib self; };

  bootOnly = standardFleet.withSuites [ suites.boot ];

  # Calling tailnet on a fleet missing `coordinator` must throw at eval time.
  missingRoleEval = builtins.tryEval (
    builtins.deepSeq
      (self.lib.mkFleetTwin {
        inherit pkgs;
        name = "missing-role-test";
        nodes = {
          ocean = {
            config = fixture.hosts.ocean;
            role = "server";
          };
        };
        suites = [
          suites.boot
          (suites.tailnet { })
        ];
      }).manifest
      true
  );

  # Calling a suite requiring `tailnet` without preceding `tailnet` must throw at eval time.
  missingSuiteDepEval = builtins.tryEval (
    builtins.deepSeq
      (standardFleet.withSuites [
        suites.boot
        {
          name = "needs-tailnet";
          requires = [ "server" ];
          requiresSuites = [ "tailnet" ];
          testScript = _: "";
        }
      ]).manifest
      true
  );

  # Duplicate nodeNumber across nodes must throw at eval time.
  duplicateNodeNumberEval = builtins.tryEval (
    builtins.deepSeq
      (self.lib.mkFleetTwin {
        inherit pkgs;
        name = "dup-node-num-test";
        nodes = {
          a = {
            config = fixture.hosts.laptop;
            role = "client";
            nodeNumber = 2;
          };
          b = {
            config = fixture.hosts.laptop;
            role = "client";
            # Default index for second sorted node is also 2 -> collision!
          };
        };
        suites = [ suites.boot ];
      }).manifest
      true
  );

  # Hyphenated node names must evaluate cleanly in manifest.
  hyphenatedFleet = self.lib.mkFleetTwin {
    inherit pkgs;
    name = "hyphenated-test";
    nodes = {
      "ks-laptop-1" = {
        config = fixture.hosts.laptop;
        role = "client";
      };
    };
    suites = [ suites.boot ];
  };

  evalNodes = standardFleet.evalNodes;

  assertions = [
    {
      name = "manifest schema_version is 1";
      ok = standardFleet.manifest.schema_version == 1;
    }
    {
      name = "manifest scenario is standard-fleet";
      ok = standardFleet.manifest.scenario == "standard-fleet";
    }
    {
      name = "manifest lists all three suites in order";
      ok =
        standardFleet.manifest.suites == [
          "boot"
          "tailnet"
          "zfs-root"
        ];
    }
    {
      name = "manifest exposes all four roles";
      ok =
        lib.sort builtins.lessThan standardFleet.manifest.roles == [
          "client"
          "coordinator"
          "server"
          "workstation"
        ];
    }
    {
      name = "withSuites overrides suite list cleanly";
      ok = bootOnly.manifest.suites == [ "boot" ];
    }
    {
      name = "missing required role fails at eval time";
      ok = !missingRoleEval.success;
    }
    {
      name = "missing required preceding suite fails at eval time";
      ok = !missingSuiteDepEval.success;
    }
    {
      name = "duplicate nodeNumber fails at eval time";
      ok = !duplicateNodeNumberEval.success;
    }
    {
      name = "hyphenated node name evaluates cleanly";
      ok = hyphenatedFleet.manifest.nodes."ks-laptop-1".role == "client";
    }
    {
      name = "fixture ocean built via mkServer preserves server kind and twin mode";
      ok =
        evalNodes.ocean.config.keystone.os.hostKind == "server"
        && evalNodes.ocean.config.keystone.os.twin.enable
        && evalNodes.ocean.config.disko.devices.disk.disk0.device == "/dev/vda";
    }
    {
      name = "fixture workstation preserves 2-disk ZFS stripe across mkTwin";
      ok =
        evalNodes.workstation.config.keystone.os.hostKind == "workstation"
        && evalNodes.workstation.config.disko.devices.zpool.rpool.mode == ""
        && evalNodes.workstation.config.disko.devices.disk.disk0.device == "/dev/vda"
        && evalNodes.workstation.config.disko.devices.disk.disk1.device == "/dev/vdb";
    }
    {
      name = "fixture laptop preserves lvm storage and laptop hostKind";
      ok =
        evalNodes.laptop.config.keystone.os.hostKind == "laptop"
        && evalNodes.laptop.config.keystone.os.storage.type == "lvm"
        && evalNodes.laptop.config.disko.devices.disk.root.device == "/dev/vda";
    }
    {
      name = "fixture mercury has headscale enabled";
      ok = evalNodes.mercury.config.services.headscale.enable;
    }
  ];

  failed = builtins.filter (a: !a.ok) assertions;
in
if failed != [ ] then
  throw "fleet-twin eval assertions failed: ${lib.concatMapStringsSep ", " (a: a.name) failed}"
else
  pkgs.runCommand "fleet-twin-eval-test" { } ''
    echo "All ${toString (builtins.length assertions)} fleet-twin eval assertions passed."
    touch "$out"
  ''
