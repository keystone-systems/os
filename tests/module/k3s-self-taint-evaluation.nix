# K3s self-taint module evaluation & reconciler test
#
# Verifies keystone.os.k3s.selfTaint defaults, custom overrides, systemd unit
# hardening/ordering, Python syntax compilation, and reconciler debounce and
# idempotency behavior.
#
# Build: nix build .#checks.x86_64-linux.k3s-self-taint-evaluation
{
  pkgs,
  lib,
  self,
}:
let
  token = pkgs.writeText "k3s-self-taint-token" "token";
  scriptPath = ../../modules/os/scripts/k3s-self-taint.py;

  evaluate =
    modules:
    (import "${pkgs.path}/nixos/lib/eval-config.nix") {
      system = "x86_64-linux";
      modules = [
        self.nixosModules.operating-system
        {
          system.stateVersion = "25.05";
          boot.loader.systemd-boot.enable = true;
          networking.hostName = "workstation";
          networking.hostId = "12345678";
          fileSystems."/" = {
            device = "/dev/vda1";
            fsType = "ext4";
          };
          keystone.hosts = {
            ocean = {
              hostname = "ocean";
              tailscaleIP = "100.64.0.6";
              role = "server";
            };
            workstation = {
              hostname = "workstation";
              tailscaleIP = "100.64.0.7";
              role = "client";
            };
          };
          keystone.os = {
            enable = true;
            storage = {
              enable = false;
              type = "lvm";
            };
            k3s = {
              enable = true;
              role = "agent";
              serverHost = "ocean";
              tokenFile = token;
            };
          };
        }
      ]
      ++ modules;
    };

  selfTaintServices =
    system:
    lib.filterAttrs (
      name: _: lib.hasPrefix "keystone-k3s-self-taint-" name
    ) system.config.systemd.services;

  defaultEval = evaluate [ ];

  configuredEval = evaluate [
    {
      keystone.os.k3s.selfTaint = {
        roaming = {
          kubeconfigFile = "/etc/rancher/k3s/roaming-taint.kubeconfig";
          checkCommand = "test ! -f /run/docked";
        };
        active-desktop = {
          taintKey = "no-actions";
          taintValue = "busy";
          taintEffect = "NoExecute";
          nodeName = "ncrmro-workstation";
          kubeconfigFile = "/run/secrets/desktop-taint.kubeconfig";
          checkCommand = "test -f /run/desktop-unlocked";
          pollIntervalSeconds = 10;
          removeDebounceSeconds = 30;
          applyDebounceSeconds = 5;
        };
        disabled-entry = {
          enable = false;
          kubeconfigFile = "/run/secrets/unused.kubeconfig";
          checkCommand = "true";
        };
      };
    }
  ];

  roamingSvc = configuredEval.config.systemd.services."keystone-k3s-self-taint-roaming";
  desktopSvc = configuredEval.config.systemd.services."keystone-k3s-self-taint-active-desktop";
in
assert lib.assertMsg (
  selfTaintServices defaultEval == { }
) "Default selfTaint = {} must not create any self-taint systemd services";

assert lib.assertMsg (
  lib.attrNames (selfTaintServices configuredEval) == [
    "keystone-k3s-self-taint-active-desktop"
    "keystone-k3s-self-taint-roaming"
  ]
) "Only enabled selfTaint entries should generate systemd services";

assert lib.assertMsg
  (
    roamingSvc.environment.KUBECONFIG == "/etc/rancher/k3s/roaming-taint.kubeconfig"
    && lib.hasInfix "--taint-key ${lib.escapeShellArg "ks.systems/roaming"}" roamingSvc.serviceConfig.ExecStart
    && lib.hasInfix "--taint-value ${lib.escapeShellArg "true"}" roamingSvc.serviceConfig.ExecStart
    && lib.hasInfix "--taint-effect ${lib.escapeShellArg "NoSchedule"}" roamingSvc.serviceConfig.ExecStart
    && lib.hasInfix "--node-name ${lib.escapeShellArg "workstation"}" roamingSvc.serviceConfig.ExecStart
    && lib.hasInfix "--poll-interval 5" roamingSvc.serviceConfig.ExecStart
    && lib.hasInfix "--remove-debounce 15" roamingSvc.serviceConfig.ExecStart
    && lib.hasInfix "--apply-debounce 0" roamingSvc.serviceConfig.ExecStart
    && roamingSvc.serviceConfig.Restart == "always"
    && roamingSvc.serviceConfig.RestartSec == "5s"
    && lib.elem "k3s.service" roamingSvc.after
    && lib.elem "network-online.target" roamingSvc.after
    && roamingSvc.serviceConfig.NoNewPrivileges == true
    && roamingSvc.serviceConfig.ProtectSystem == "strict"
  )
  "Default self-taint service must use ks.systems/<name>, NoSchedule, 5s/15s/0s timings, and systemd hardening";

assert lib.assertMsg (
  desktopSvc.environment.KUBECONFIG == "/run/secrets/desktop-taint.kubeconfig"
  && lib.hasInfix "--taint-key ${lib.escapeShellArg "no-actions"}" desktopSvc.serviceConfig.ExecStart
  && lib.hasInfix "--taint-value ${lib.escapeShellArg "busy"}" desktopSvc.serviceConfig.ExecStart
  && lib.hasInfix "--taint-effect ${lib.escapeShellArg "NoExecute"}" desktopSvc.serviceConfig.ExecStart
  && lib.hasInfix "--node-name ${lib.escapeShellArg "ncrmro-workstation"}" desktopSvc.serviceConfig.ExecStart
  && lib.hasInfix "--poll-interval 10" desktopSvc.serviceConfig.ExecStart
  && lib.hasInfix "--remove-debounce 30" desktopSvc.serviceConfig.ExecStart
  && lib.hasInfix "--apply-debounce 5" desktopSvc.serviceConfig.ExecStart
) "Custom self-taint overrides must propagate to ExecStart and KUBECONFIG";

pkgs.runCommand "k3s-self-taint-evaluation"
  {
    nativeBuildInputs = [ pkgs.python3 ];
  }
  ''
    PYTHONDONTWRITEBYTECODE=1 python3 - ${scriptPath} <<'PY'
    import importlib.util
    import os
    import sys
    import tempfile

    spec = importlib.util.spec_from_file_location("k3s_self_taint", sys.argv[1])
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    with tempfile.TemporaryDirectory() as tmp:
        kubeconfig = os.path.join(tmp, "kubeconfig")
        with open(kubeconfig, "w", encoding="utf-8") as fh:
            fh.write("apiVersion: v1\nkind: Config\n")

        state = {
            "want": True,
            "rv": "10",
            "taints": [{"key": "unrelated", "value": "keep", "effect": "NoSchedule"}],
            "patch_calls": 0,
            "get_calls": 0,
            "fail_next_patch": False,
        }

        r = mod.SelfTaintReconciler(
            node_name="workstation",
            taint_key="ks.systems/roaming",
            taint_value="true",
            taint_effect="NoSchedule",
            kubeconfig=kubeconfig,
            check_command="true",
            remove_debounce=15,
            apply_debounce=0,
            resync_interval=60.0,
        )
        r.run_check = lambda: state["want"]

        def fake_get():
            state["get_calls"] += 1
            return state["rv"], [dict(t) for t in state["taints"]], True

        def fake_patch(rv, new_taints, had_field):
            state["patch_calls"] += 1
            if state["fail_next_patch"] or rv != state["rv"]:
                state["fail_next_patch"] = False
                return False
            state["rv"] = str(int(state["rv"]) + 1)
            state["taints"] = [dict(t) for t in new_taints]
            return True

        r.get_node_state = fake_get
        r.patch_taints = fake_patch

        # Apply immediately (apply_debounce=0) preserving unrelated taint
        assert r.step(0.0) == "applied"
        assert state["patch_calls"] == 1
        assert any(t["key"] == "unrelated" for t in state["taints"])
        # Unchanged state within resync_interval does not query or patch again
        assert r.step(5.0) == "unchanged"
        assert state["get_calls"] == 1

        # Probe error fails closed without disturbing synced state or removing taint
        state["want"] = None
        assert r.step(8.0) == "check-error"
        assert state["patch_calls"] == 1

        # Flap to non-zero for 10s (< 15s remove_debounce) then back to 0
        state["want"] = False
        assert r.step(10.0) == "debouncing"
        assert r.step(20.0) == "debouncing"
        assert state["patch_calls"] == 1
        state["want"] = True
        assert r.step(22.0) == "unchanged"
        assert state["patch_calls"] == 1

        # External drift cleared behind reconciler's back heals on resync (>= 60s)
        state["taints"] = [{"key": "unrelated", "value": "keep", "effect": "NoSchedule"}]
        assert r.step(65.0) == "applied"
        assert state["patch_calls"] == 2
        assert any(t["key"] == "ks.systems/roaming" for t in state["taints"])

        # Conflict on patch returns error and retries cleanly on next poll
        state["want"] = False
        assert r.step(70.0) == "debouncing"
        state["fail_next_patch"] = True
        assert r.step(85.0) == "error"
        assert r.step(90.0) == "removed"
        assert [t["key"] for t in state["taints"]] == ["unrelated"]
        assert r.step(95.0) == "unchanged"

        # Apply debounce test
        r2 = mod.SelfTaintReconciler(
            node_name="workstation",
            taint_key="no-actions",
            taint_value="true",
            taint_effect="NoExecute",
            kubeconfig=kubeconfig,
            check_command="true",
            remove_debounce=0,
            apply_debounce=10,
        )
        r2.run_check = lambda: True
        r2.get_node_state = lambda: ("1", [], False)
        patched = []
        r2.patch_taints = lambda rv, nt, hf: (patched.append((rv, nt, hf)) or True)
        assert r2.step(100.0) == "debouncing"
        assert r2.step(105.0) == "debouncing"
        assert patched == []
        assert r2.step(110.0) == "applied"
        assert len(patched) == 1
        assert patched[0][2] is False
    PY

    touch "$out"
  ''
