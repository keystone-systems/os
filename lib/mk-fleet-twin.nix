# Higher-order fleet digital-twin builder (`lib.mkFleetTwin`).
#
# Composes evaluated NixOS host configurations (built via `mkServer`,
# `mkWorkstation`, `mkLaptop`, or `mkFleet`) through `lib.mkTwin` into a single
# NixOS VM test (`pkgs.testers.runNixOSTest`) with:
#   - Role-based addressing (`server`, `workstation`, `client`, `offsite`, `coordinator`)
#   - Eval-time suite role & ordering validation (`suite.requires`, `suite.requiresSuites`)
#   - Deterministic VLAN networking (validated unique `nodeNumber`s in `1..254`)
#   - Built-in Python phase, suite, and guest `systemd-analyze` telemetry emission
#     (to `$KS_SYSTEST_TELEMETRY_OUT` when driven by `bin/ks-systest`, and to
#     `$out/telemetry.json` inside sandboxed builds)
#   - Top-level `manifest`, `evalNodes`, and `withSuites` attributes for fast iteration
{
  lib,
  mkTwin,
}:
let
  indent =
    spaces: text:
    let
      prefix = lib.concatStrings (builtins.genList (_: " ") spaces);
    in
    lib.concatMapStringsSep "\n" (line: if line == "" then "" else prefix + line) (
      lib.splitString "\n" text
    );

  mkFleetTwin =
    {
      pkgs,
      name,
      nodes,
      suites ? [ ],
      extraTestScript ? "",
      vlan ? 1,
      globalTimeout ? 1800,
      fidelity ? "fast",
      sharedModules ? [ ],
      sharedHosts ? { },
    }@origArgs:
    let
      _checkVlan =
        if vlan < 1 || vlan > 254 then
          throw "mkFleetTwin '${name}': vlan ${toString vlan} must be in 1..254"
        else
          true;

      nodeNames = builtins.attrNames nodes;

      # Assign deterministic 1-based VLAN node numbers unless explicitly set.
      indexedNodes = lib.listToAttrs (
        lib.imap1 (
          idx: nodeName:
          let
            spec = nodes.${nodeName};
            nodeNumber = spec.nodeNumber or idx;
          in
          if nodeNumber < 1 || nodeNumber > 254 then
            throw "mkFleetTwin '${name}': node '${nodeName}' has nodeNumber ${toString nodeNumber} outside 1..254"
          else
            lib.nameValuePair nodeName (
              spec
              // {
                inherit nodeNumber;
                ip = "192.168.${toString vlan}.${toString nodeNumber}";
                role = spec.role or (throw "mkFleetTwin '${name}': node '${nodeName}' must declare a `role`");
              }
            )
        ) nodeNames
      );

      # Reject colliding nodeNumbers (which would collide on VLAN IPs and QEMU MACs).
      allNodeNumbers = map (n: indexedNodes.${n}.nodeNumber) nodeNames;
      _checkUniqueNodeNumbers =
        if builtins.length (lib.unique allNodeNumbers) != builtins.length allNodeNumbers then
          throw "mkFleetTwin '${name}': duplicate nodeNumber in [${
            lib.concatMapStringsSep ", " toString allNodeNumbers
          }]"
        else
          true;

      availableRoles = lib.unique (map (n: n.role) (builtins.attrValues indexedNodes));
      roleSet = lib.genAttrs availableRoles (_: true);

      nodesByRole = lib.genAttrs availableRoles (
        role: builtins.filter (n: indexedNodes.${n}.role == role) nodeNames
      );

      # Validate suite names (unique), required roles, and required preceding suites.
      validatedSuites =
        let
          step =
            acc: suite:
            let
              suiteName = suite.name or (throw "mkFleetTwin '${name}': every suite must have a `name`");
              missingRoles = builtins.filter (r: !(roleSet ? ${r})) (suite.requires or [ ]);
              missingSuites = builtins.filter (s: !(builtins.elem s acc.seen)) (suite.requiresSuites or [ ]);
            in
            if builtins.elem suiteName acc.seen then
              throw "mkFleetTwin '${name}': duplicate suite '${suiteName}'"
            else if missingRoles != [ ] then
              throw (
                "mkFleetTwin '${name}': suite '${suiteName}' requires role(s) "
                + "[${lib.concatStringsSep ", " missingRoles}], but fleet only defines "
                + "[${lib.concatStringsSep ", " availableRoles}]"
              )
            else if missingSuites != [ ] then
              throw (
                "mkFleetTwin '${name}': suite '${suiteName}' requires preceding suite(s) "
                + "[${lib.concatStringsSep ", " missingSuites}]"
              )
            else
              {
                seen = acc.seen ++ [ suiteName ];
                list = acc.list ++ [ suite ];
              };
        in
        (lib.foldl' step {
          seen = [ ];
          list = [ ];
        } suites).list;

      qemu-common = import (pkgs.path + "/nixos/lib/qemu-common.nix") {
        inherit (pkgs) lib stdenv;
      };

      # Every node can resolve every other node by hostname on the test VLAN.
      autoHosts = lib.foldl' (
        acc: nodeName:
        let
          spec = indexedNodes.${nodeName};
          hostName = spec.config.config.networking.hostName or nodeName;
          aliases = lib.unique (
            [
              nodeName
              hostName
            ]
            ++ (spec.hostAliases or [ ])
          );
        in
        acc // { ${spec.ip} = (acc.${spec.ip} or [ ]) ++ aliases; }
      ) sharedHosts nodeNames;

      # Build the evaluated twinned NixOS configuration for each node.
      twinnedNodes = lib.mapAttrs (
        nodeName: spec:
        let
          useZfsRoot = spec.useZfsRoot or false;
          applyTwin = spec.applyTwin or true;
          memorySize = spec.memorySize or 2048;
          cores = spec.cores or 2;
          diskSize = spec.diskSize or 8192;
          emptyDiskImages = spec.emptyDiskImages or [ ];

          suiteNodeModules = lib.concatMap (
            suite:
            if suite ? nodeModules then
              let
                m = suite.nodeModules {
                  inherit
                    nodeName
                    spec
                    indexedNodes
                    nodesByRole
                    pkgs
                    lib
                    ;
                };
              in
              lib.toList m
            else
              [ ]
          ) validatedSuites;

          vmPlumbingModule =
            { lib, ... }:
            {
              imports = [
                (pkgs.path + "/nixos/modules/virtualisation/qemu-vm.nix")
                (pkgs.path + "/nixos/lib/testing/nixos-test-base.nix")
              ]
              ++ lib.optional useZfsRoot ../tests/twins/zfs-root.nix;

              networking.useDHCP = lib.mkForce false;
              networking.defaultGateway = lib.mkForce null;
              networking.networkmanager.unmanaged = [ "interface-name:eth1" ];
              networking.interfaces = lib.mkForce {
                eth1.ipv4.addresses = [
                  {
                    address = spec.ip;
                    prefixLength = 24;
                  }
                ];
              };
              networking.hosts = autoHosts;
              virtualisation.qemu.options = qemu-common.qemuNICFlags 1 vlan spec.nodeNumber;

              # Shared-store VMs boot via qemu-vm.nix without Disko LUKS/credstore initrd units.
              boot.resumeDevice = lib.mkForce "";
              boot.initrd.luks.devices = lib.mkForce { };
              boot.initrd.systemd.contents."/etc/fstab".text = lib.mkForce "";
              boot.initrd.systemd.targets.initrd-switch-root.conflicts = lib.mkForce [ ];
              boot.initrd.systemd.targets.initrd-switch-root.after = lib.mkForce [ ];
              boot.initrd.systemd.services.import-rpool-bare.enable = lib.mkForce false;
              boot.initrd.systemd.services.rpool-load-key.enable = lib.mkForce false;
              boot.initrd.systemd.services.zfs-import-rpool.enable = lib.mkIf useZfsRoot (lib.mkForce true);
              boot.zfs.extraPools = lib.mkForce [ ];

              virtualisation = {
                inherit
                  memorySize
                  cores
                  diskSize
                  emptyDiskImages
                  ;
                useDefaultFilesystems = !useZfsRoot;
                writableStore = true;
              };
            };

          combinedExtraModules = [
            vmPlumbingModule
          ]
          ++ sharedModules
          ++ suiteNodeModules
          ++ (spec.extraModules or [ ]);
        in
        if applyTwin then
          mkTwin (
            (spec.twinArgs or { })
            // {
              nixosConfiguration = spec.config;
              extraModules = (spec.twinArgs.extraModules or [ ]) ++ combinedExtraModules;
            }
          )
        else
          spec.config.extendModules {
            modules = combinedExtraModules;
          }
      ) indexedNodes;

      fleetContext =
        assert _checkVlan && _checkUniqueNodeNumbers;
        {
          inherit
            name
            fidelity
            vlan
            nodeNames
            availableRoles
            nodesByRole
            ;
          nodes = lib.mapAttrs (nodeName: spec: {
            inherit (spec) role ip nodeNumber;
            hostname = twinnedNodes.${nodeName}.config.networking.hostName;
            memorySize = spec.memorySize or 2048;
            cores = spec.cores or 2;
            diskSize = spec.diskSize or 8192;
            useZfsRoot = spec.useZfsRoot or false;
          }) indexedNodes;
        };

      manifest = {
        schema_version = 1;
        scenario = name;
        inherit fidelity;
        suites = map (s: s.name) validatedSuites;
        roles = availableRoles;
        nodes = fleetContext.nodes;
      };

      renderSuiteBlock =
        suiteName: rawBody:
        let
          trimmed = lib.trim rawBody;
          body = if trimmed == "" then "pass" else rawBody;
        in
        ''
          with ks_suite(${builtins.toJSON suiteName}):
          ${indent 4 body}
        '';

      suiteScripts = map (
        suite:
        let
          body =
            if builtins.isFunction suite.testScript then
              suite.testScript {
                inherit fleetContext pkgs lib;
                nodes = lib.mapAttrs (_: n: n.config) twinnedNodes;
              }
            else
              suite.testScript;
        in
        renderSuiteBlock suite.name body
      ) validatedSuites;

      extraBody =
        if builtins.isFunction extraTestScript then
          extraTestScript {
            inherit fleetContext pkgs lib;
            nodes = lib.mapAttrs (_: n: n.config) twinnedNodes;
          }
        else
          extraTestScript;

      allBlocks =
        suiteScripts ++ lib.optional (lib.trim extraBody != "") (renderSuiteBlock "extra" extraBody);

      combinedTestScript = ''
        import contextlib
        import json
        import os
        import re
        import shlex
        import time
        from typing import Any

        KS_FLEET: dict[str, Any] = json.loads(${builtins.toJSON (builtins.toJSON fleetContext)})
        KS_HOSTS = {m.name: m for m in machines}
        KS_ROLE_HOSTS: dict[str, list[str]] = json.loads(${builtins.toJSON (builtins.toJSON nodesByRole)})
        KS_TAILNET_IPS: dict[str, str] = {}

        _ks_t0 = time.monotonic()
        _ks_telemetry: dict[str, Any] = {
            "schema_version": 1,
            "scenario": KS_FLEET["name"],
            "fidelity": KS_FLEET["fidelity"],
            "passed": False,
            "error": None,
            "total_duration_seconds": 0.0,
            "phases": [],
            "suites": [],
            "guest_boot": {},
        }

        def _ks_write_telemetry():
            _ks_telemetry["total_duration_seconds"] = round(time.monotonic() - _ks_t0, 4)
            payload = json.dumps(_ks_telemetry, indent=2, sort_keys=True) + "\n"
            targets = []
            env_out = os.environ.get("KS_SYSTEST_TELEMETRY_OUT")
            if env_out:
                targets.append(env_out)
            nix_out = os.environ.get("out")
            if nix_out and os.path.isdir(nix_out) and os.access(nix_out, os.W_OK):
                targets.append(os.path.join(nix_out, "telemetry.json"))
            for path in targets:
                try:
                    parent = os.path.dirname(path)
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write(payload)
                except OSError as exc:
                    print(f"ks-systest warning: failed to write telemetry to {path}: {exc}")

        @contextlib.contextmanager
        def ks_phase(phase_name, role="fleet", node=None):
            t_start = time.monotonic()
            status = "pass"
            try:
                yield
            except Exception:
                status = "fail"
                raise
            finally:
                entry: dict[str, Any] = {
                    "phase": phase_name,
                    "role": role,
                    "duration_seconds": round(time.monotonic() - t_start, 4),
                    "status": status,
                }
                if node is not None:
                    entry["node"] = node
                _ks_telemetry["phases"].append(entry)

        @contextlib.contextmanager
        def ks_suite(suite_name):
            t_start = time.monotonic()
            err = None
            passed = False
            try:
                with subtest(f"suite:{suite_name}"):
                    yield
                passed = True
            except Exception as exc:
                # Record sanitized error type only (never raw command arguments/secrets).
                err = type(exc).__name__
                raise
            finally:
                _ks_telemetry["suites"].append({
                    "suite": suite_name,
                    "passed": passed,
                    "duration_seconds": round(time.monotonic() - t_start, 4),
                    "error": err,
                })
                _ks_write_telemetry()

        def ks_parse_systemd_duration(token):
            token = token.strip()
            total = 0.0
            for val, unit in re.findall(r"([0-9]+(?:\.[0-9]+)?)(min|ms|us|s)", token):
                v = float(val)
                if unit == "min":
                    total += v * 60.0
                elif unit == "s":
                    total += v
                elif unit == "ms":
                    total += v / 1000.0
                elif unit == "us":
                    total += v / 1_000_000.0
            return round(total, 4)

        def ks_collect_guest_boot(node_name, host):
            role = KS_FLEET["nodes"][node_name]["role"]
            entry: dict[str, Any] = {"node": node_name, "role": role}
            rc, out = host.execute("systemd-analyze time 2>/dev/null")
            if rc == 0:
                m_k = re.search(r"([0-9.a-z ]+?)\s+\(kernel\)", out)
                m_i = re.search(r"([0-9.a-z ]+?)\s+\(initrd\)", out)
                m_u = re.search(r"([0-9.a-z ]+?)\s+\(userspace\)", out)
                m_t = re.search(r"=\s*([0-9.a-z ]+)", out)
                if m_k:
                    entry["kernel_seconds"] = ks_parse_systemd_duration(m_k.group(1))
                if m_i:
                    entry["initrd_seconds"] = ks_parse_systemd_duration(m_i.group(1))
                if m_u:
                    entry["userspace_seconds"] = ks_parse_systemd_duration(m_u.group(1))
                if m_t:
                    entry["total_seconds"] = ks_parse_systemd_duration(m_t.group(1))
            rc_b, blame = host.execute("systemd-analyze blame --no-pager 2>/dev/null | head -n 5")
            if rc_b == 0:
                top_units = []
                for line in blame.splitlines():
                    # Unit names never contain whitespace; durations like "1min 12.345s" can.
                    parts = line.strip().rsplit(None, 1)
                    if len(parts) == 2:
                        top_units.append({
                            "unit": parts[1].strip(),
                            "duration_seconds": ks_parse_systemd_duration(parts[0]),
                        })
                entry["top_units"] = top_units
            _ks_telemetry["guest_boot"][node_name] = entry

        try:
        ${indent 4 (lib.concatStringsSep "\n" allBlocks)}
            _ks_telemetry["passed"] = True
        except Exception as exc:
            _ks_telemetry["error"] = type(exc).__name__
            raise
        finally:
            _ks_write_telemetry()
      '';

      baseTest = pkgs.testers.runNixOSTest {
        inherit name globalTimeout;
        skipLint = true;
        nodes = { };
        driverConfiguration = {
          vlans = lib.mkForce [ vlan ];
          vms = lib.mkForce (
            lib.mapAttrs (nodeName: twin: {
              name = nodeName;
              start_script = lib.getExe twin.config.system.build.vm;
            }) twinnedNodes
          );
        };
        testScript = combinedTestScript;
      };
    in
    baseTest
    // {
      inherit manifest;
      evalNodes = twinnedNodes;
      withSuites = newSuites: mkFleetTwin (origArgs // { suites = newSuites; });
    };
in
mkFleetTwin
