# Host-agnostic SMART textfile collector and NVMe endurance defaults

- Added `keystone.os.observability.smartMetrics` (`modules/os/smart-metrics.nix` + `modules/os/scripts/smartmon-metrics.py`) to collect numeric SMART health and NVMe endurance metrics atomically via `smartctl --scan --json` and `smartctl --json -a` (with `-n standby,200`, JSON power-mode corroboration, and non-waking udev/sysfs hardware ID matching for standby HDDs) into `keystone.os.observability.nodeExporter.textfileDirectory` (`/var/lib/prometheus-node-exporter/smartmon.prom`), with per-disk missing/replacement detection and configurable `missingTtlDays` (default 30d).
- Added `keystone.os.nvmeEndurance` (`modules/os/nvme-endurance.nix`) for opt-in `zswap` (`zstd`, bounded pool, shrinker — preserving laptop hibernation and asserting mutual exclusion with `zram`) and `mkDefault` bounded RAM-backed `/tmp` `tmpfs`.
- Added `tests/module/smart-endurance-evaluation.nix` and `tests/module/test-smartmon-metrics.py` registered under `checks.<system>.smart-endurance-evaluation` in `flake.nix`.
- Refs: `ks/os#163`, `ncrmro/product#12` (`PRD-0012` SR-7), `ncrmro/research#143`.
