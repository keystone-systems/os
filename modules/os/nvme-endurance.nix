# Keystone OS NVMe Endurance & Swap Hygiene Module [EXPERIMENTAL]
#
# Provides opt-in Fleet OS defaults for reducing NVMe write amplification:
# - zswap (zstd compressed write-back RAM cache in front of encrypted swap,
#   preserving laptop suspend-to-disk hibernation)
# - bounded RAM-backed /tmp tmpfs (via mkDefault so hosts can override cleanly)
#
# Pair with `keystone.os.storage.zfs.arcMax` on ZFS hosts (periodic ZFS TRIM is
# already enabled by `modules/os/storage.nix` on ZFS hosts).
#
# Opt-in because zswap modifies boot.kernelParams (requiring a reboot) and
# conflicts with zramSwap / keystone.os.zram.
#
# Refs ks/os#163, ncrmro/product#12 (PRD-0012 SR-7), ncrmro/research#143.
{
  lib,
  config,
  ...
}:
let
  osCfg = config.keystone.os;
  cfg = osCfg.nvmeEndurance;
  hasZram = config.zramSwap.enable || (osCfg.zram.enable or false);
  hasDiskSwap = config.swapDevices != [ ] || ((osCfg.storage.swap.size or "0") != "0");
in
{
  options.keystone.os.nvmeEndurance = {
    enable = lib.mkEnableOption ''
      fleet NVMe write-reduction defaults (zswap compressed swap cache and bounded /tmp tmpfs;
      opt-in because zswap conflicts with zram and requires a reboot)
    '';

    zswap = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          Enable kernel zswap (zstd + shrinker) in front of disk swap to absorb
          ephemeral swap churn in RAM while preserving suspend-to-disk hibernation.
        '';
      };

      maxPoolPercent = lib.mkOption {
        type = lib.types.ints.between 5 50;
        default = 20;
        description = "Maximum percentage of RAM used by the zswap compressed swap cache.";
      };
    };

    tmpfsTmp = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Mount /tmp on a bounded RAM-backed tmpfs to keep ephemeral scratch off NVMe.";
      };

      size = lib.mkOption {
        type = lib.types.str;
        default = "8G";
        description = "Hard size cap for RAM-backed /tmp tmpfs (applied via mkDefault).";
      };
    };
  };

  config = lib.mkIf (osCfg.enable && cfg.enable) {
    assertions = [
      {
        assertion = !(cfg.zswap.enable && hasZram);
        message = "keystone.os.nvmeEndurance.zswap.enable cannot be combined with zramSwap.enable or keystone.os.zram.enable (double compression wastes CPU and starves zram).";
      }
    ];

    warnings = lib.optional (cfg.zswap.enable && !hasDiskSwap) ''
      keystone.os.nvmeEndurance.zswap.enable is true, but neither swapDevices nor
      keystone.os.storage.swap.size is configured; zswap will remain inert without disk swap.
    '';

    boot.kernelParams = lib.mkIf cfg.zswap.enable [
      "zswap.enabled=1"
      "zswap.compressor=zstd"
      "zswap.max_pool_percent=${toString cfg.zswap.maxPoolPercent}"
      "zswap.shrinker_enabled=1"
    ];

    boot.tmp = lib.mkIf cfg.tmpfsTmp.enable {
      useTmpfs = lib.mkDefault true;
      tmpfsSize = lib.mkDefault cfg.tmpfsTmp.size;
    };
  };
}
