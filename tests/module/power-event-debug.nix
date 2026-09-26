{
  pkgs,
  lib,
  self,
}:
let
  nixosSystem = import "${pkgs.path}/nixos/lib/eval-config.nix";
  baseModule = {
    system.stateVersion = "25.05";
    boot.loader.systemd-boot.enable = true;
    keystone.os = {
      enable = true;
      storage = {
        type = "lvm";
        devices = [ "/dev/vda" ];
      };
      users.testuser = {
        fullName = "Test User";
        initialPassword = "testpass";
        admin = true;
      };
    };
    fileSystems."/" = {
      device = lib.mkForce "/dev/pool/root";
      fsType = lib.mkForce "ext4";
    };
  };
  evaluate =
    extraModule:
    nixosSystem {
      system = "x86_64-linux";
      modules = [
        self.nixosModules.operating-system
        baseModule
        extraModule
      ];
    };
  disabled = evaluate { };
  enabled = evaluate {
    keystone.os.power.debug.enable = true;
  };
  hookName = "systemd/system-sleep/keystone-power-event-debug";
  hook = enabled.config.environment.etc.${hookName}.source;
  wiringIsValid =
    !(builtins.hasAttr hookName disabled.config.environment.etc)
    && !(disabled.config.systemd.services ? keystone-power-debug-messages)
    && builtins.hasAttr hookName enabled.config.environment.etc
    && enabled.config.systemd.services ? keystone-power-debug-messages
    && lib.hasInfix "pm_print_times" enabled.config.systemd.services.keystone-power-debug-messages.script
    && enabled.config.systemd.services ? keystone-power-debug-previous-boot
    && builtins.elem "d /var/lib/keystone/power-events 0700 root root - -" enabled.config.systemd.tmpfiles.rules;
in
pkgs.runCommand "power-event-debug"
  {
    nativeBuildInputs = [ pkgs.gnugrep ];
  }
  ''
    ${lib.optionalString (!wiringIsValid) ''
      echo 'FAIL: unexpected power debug module wiring' >&2
      exit 1
    ''}

    fixture="$TMPDIR/fixture"
    state="$TMPDIR/state"
    run="$TMPDIR/run"
    mkdir -p \
      "$fixture/sys/power/suspend_stats" \
      "$fixture/sys/kernel/debug/amd_pmc" \
      "$fixture/sys/firmware/acpi/interrupts" \
      "$fixture/sys/class/power_supply/AC" \
      "$fixture/sys/class/power_supply/BAT0" \
      "$fixture/sys/bus/pci/devices/0000:00:08.1/power" \
      "$fixture/sys/bus/usb/devices/1-1/power" \
      "$fixture/proc/acpi/button/lid/LID0" \
      "$fixture/proc/sys/kernel/random"
    mkdir -p "$fixture/sys/class/dmi/id" "$fixture/sys/fs/pstore"

    printf '9\n' > "$fixture/sys/power/pm_wakeup_irq"
    printf '1813532317\n' > "$fixture/sys/power/suspend_stats/last_hw_sleep"
    printf 'success: 4\n' > "$fixture/sys/power/suspend_stats/success"
    printf 'S0ix Residency: 100\n' > "$fixture/sys/kernel/debug/amd_pmc/s0ix_stats"
    printf 'SMU FW: test\n' > "$fixture/sys/kernel/debug/amd_pmc/smu_fw_info"
    printf 'Idle Mask: 0xff\n' > "$fixture/sys/kernel/debug/amd_pmc/amd_pmc_idlemask"
    printf 'before-wakeup-source\n' > "$fixture/sys/kernel/debug/wakeup_sources"
    printf '1\n' > "$fixture/sys/firmware/acpi/interrupts/gpe00"
    printf 'POWER_SUPPLY_NAME=AC\nPOWER_SUPPLY_ONLINE=0\n' > "$fixture/sys/class/power_supply/AC/uevent"
    printf 'POWER_SUPPLY_NAME=BAT0\nPOWER_SUPPLY_STATUS=Discharging\nPOWER_SUPPLY_CAPACITY=72\n' > "$fixture/sys/class/power_supply/BAT0/uevent"
    printf 'enabled\n' > "$fixture/sys/bus/pci/devices/0000:00:08.1/power/wakeup"
    printf 'PCI_SLOT_NAME=0000:00:08.1\nDRIVER=pcieport\n' > "$fixture/sys/bus/pci/devices/0000:00:08.1/uevent"
    printf 'disabled\n' > "$fixture/sys/bus/usb/devices/1-1/power/wakeup"
    printf 'PRODUCT=1d6b/2/614\n' > "$fixture/sys/bus/usb/devices/1-1/uevent"
    printf 'state: closed\n' > "$fixture/proc/acpi/button/lid/LID0/state"
    printf 'test-boot-id\n' > "$fixture/proc/sys/kernel/random/boot_id"
    printf 'MemTotal: 1024 kB\nSwapTotal: 512 kB\n' > "$fixture/proc/meminfo"
    printf '3.1\n' > "$fixture/sys/class/dmi/id/bios_version"
    printf 'Framework\n' > "$fixture/sys/class/dmi/id/sys_vendor"
    printf 'pstore trace\n' > "$fixture/sys/fs/pstore/dmesg-efi-1"
    printf '           9: 1 2 3 4 IR-IO-APIC 9-fasteoi acpi\n' > "$fixture/proc/interrupts"

    busctl="$TMPDIR/busctl"
    printf '#!/bin/sh\ncase "$*" in *LidClosed) echo "b true" ;; *Docked) echo "b false" ;; esac\n' > "$busctl"
    chmod +x "$busctl"

    export KEYSTONE_POWER_EVENT_ROOT="$state"
    export KEYSTONE_POWER_EVENT_RUN_ROOT="$run"
    export KEYSTONE_POWER_EVENT_SYS_ROOT="$fixture/sys"
    export KEYSTONE_POWER_EVENT_PROC_ROOT="$fixture/proc"
    export KEYSTONE_POWER_EVENT_DEBUG_ROOT="$fixture/sys/kernel/debug"
    export KEYSTONE_POWER_EVENT_BUSCTL="$busctl"
    export KEYSTONE_POWER_EVENT_PSTORE_ROOT="$fixture/sys/fs/pstore"
    export KEYSTONE_POWER_EVENT_PSTORE_ARCHIVE="$fixture/archive"
    mkdir -p "$fixture/archive"
    printf "archived trace\n" > "$fixture/archive/dmesg-old"

    ${hook} pre suspend
    event="$(find "$state" -mindepth 1 -maxdepth 1 -type d -print -quit)"
    test -n "$event"
    grep -Fx '9' "$event/before/pm_wakeup_irq.txt"
    grep -F '9-fasteoi acpi' "$event/before/pm_wakeup_irq_interrupt.txt"
    grep -F 'last_hw_sleep' "$event/before/suspend_stats.txt"
    grep -Fx '1813532317' "$event/before/suspend_stats.txt"
    grep -Fx 'before-wakeup-source' "$event/before/wakeup_sources.txt"
    grep -F 'gpe00' "$event/before/acpi_interrupts.txt"
    grep -F 'state: closed' "$event/before/lid_and_dock.txt"
    grep -F 'POWER_SUPPLY_ONLINE=0' "$event/before/power_supplies.txt"
    grep -F 'POWER_SUPPLY_CAPACITY=72' "$event/before/power_supplies.txt"
    grep -F 'pci:0000:00:08.1' "$event/before/enabled_wakeup_devices.txt"
    ! grep -F 'usb:1-1' "$event/before/enabled_wakeup_devices.txt"
    grep -F 'SwapTotal: 512 kB' "$event/before/meminfo.txt"
    grep -Fx '3.1' "$event/before/bios_version.txt"
    grep -F 'cros_ec device' "$event/before/framework_ec/status.txt"

    # Framework EC reads require both DMI and the device and are snapshots only.
    ec_device="$TMPDIR/cros_ec"
    ectool="$TMPDIR/ectool"
    touch "$ec_device"
    printf '#!/bin/sh\nprintf "EC %%s\\n" "$*"\n' > "$ectool"
    chmod +x "$ectool"
    export KEYSTONE_POWER_EVENT_EC_DEVICE="$ec_device"
    export KEYSTONE_POWER_EVENT_FRAMEWORK_TOOL="$ectool"

    # A service restart in the same boot cannot label an active event incomplete.
    rm -rf "$run"
    ${hook} boot
    test ! -e "$event/incomplete.txt"
    mkdir -p "$run"

    printf '42\n' > "$fixture/sys/power/pm_wakeup_irq"
    printf '          42: 5 6 7 8 PCI-MSI 42-edge xhci_hcd\n' >> "$fixture/proc/interrupts"
    printf 'after-wakeup-source\n' > "$fixture/sys/kernel/debug/wakeup_sources"
    printf '7\n' > "$fixture/sys/firmware/acpi/interrupts/gpe00"
    ${hook} post suspend

    test "$(find "$state" -mindepth 1 -maxdepth 1 -type d | wc -l)" -eq 1
    grep -Fx '42' "$event/after/pm_wakeup_irq.txt"
    grep -F 'xhci_hcd' "$event/after/pm_wakeup_irq_interrupt.txt"
    grep -Fx 'after-wakeup-source' "$event/after/wakeup_sources.txt"
    grep -Fx '7' "$event/after/acpi_interrupts.txt"
    grep -F 'S0ix Residency: 100' "$event/after/amd_pmc_s0ix_stats.txt"
    grep -F 'phase=pre' "$event/metadata.txt"
    grep -F 'phase=post' "$event/metadata.txt"
    grep -F 'SwapTotal: 512 kB' "$event/after/meminfo.txt"
    grep -Fx 'EC --driver cros-ec --console recent' "$event/after/framework_ec/console.txt"
    grep -Fx 'EC --driver cros-ec --uptimeinfo' "$event/after/framework_ec/uptime.txt"
    grep -Fx 'EC --driver cros-ec --versions' "$event/after/framework_ec/version.txt"
    test -e "$event/completed"
    test ! -e "$run/current-suspend"

    # Separate action keys preserve suspend-then-hibernate phase pairing.
    ${hook} pre suspend
    suspend_event="$(cat "$run/current-suspend")"
    ${hook} pre hibernate
    hibernate_event="$(cat "$run/current-hibernate")"
    ${hook} post suspend
    test -e "$suspend_event/completed"
    test ! -e "$hibernate_event/completed"
    ${hook} post hibernate
    test -e "$hibernate_event/completed"

    # An older boot's unpaired pre is explicitly uncertain and collected once.
    ${hook} pre suspend
    unfinished="$(cat "$run/current-suspend")"
    printf 'new-boot-id\n' > "$fixture/proc/sys/kernel/random/boot_id"
    journalctl="$TMPDIR/journalctl"
    printf '#!/bin/sh\necho "journal for $*"\n' > "$journalctl"
    chmod +x "$journalctl"
    export KEYSTONE_POWER_EVENT_JOURNALCTL="$journalctl"
    ${hook} boot
    grep -F 'cause unknown' "$unfinished/incomplete.txt"
    grep -F 'test-boot-id' "$unfinished/previous-boot-journal.txt"
    grep -Fx 'pstore trace' "$unfinished/previous-boot-pstore/live/dmesg-efi-1"
    test -e "$unfinished/previous-boot-collected"
    printf 'different trace\n' > "$fixture/sys/fs/pstore/dmesg-efi-1"
    ${hook} boot
    grep -Fx 'pstore trace' "$unfinished/previous-boot-pstore/live/dmesg-efi-1"

    # Failed journal collection leaves the event eligible for a later retry.
    printf 'older-boot-id\n' > "$fixture/proc/sys/kernel/random/boot_id"
    ${hook} pre suspend
    retry_event="$(cat "$run/current-suspend")"
    printf 'newest-boot-id\n' > "$fixture/proc/sys/kernel/random/boot_id"
    printf '#!/bin/sh\nexit 1\n' > "$journalctl"
    ${hook} boot
    test ! -e "$retry_event/previous-boot-collected"
    grep -Fx "archived trace" "$retry_event/previous-boot-pstore/archive/dmesg-old"
    printf '#!/bin/sh\necho recovered\n' > "$journalctl"
    ${hook} boot
    grep -Fx recovered "$retry_event/previous-boot-journal.txt"
    test -e "$retry_event/previous-boot-collected"

    # Failed output writes must not be marked as a completed recovery.
    full_event="$state/20000103-full"
    mkdir -p "$full_event"
    printf 'old-boot\n' > "$full_event/boot-id"
    ln -s /dev/full "$full_event/previous-boot-journal.partial"
    ${hook} boot
    test ! -e "$full_event/journal-collected"
    ${hook} boot
    test -e "$full_event/journal-collected"

    # Existing snapshots use only metadata.txt; distinguish pre-only from returned.
    legacy="$state/20000101-legacy"
    legacy_complete="$state/20000102-legacy"
    mkdir -p "$legacy" "$legacy_complete"
    printf 'phase=pre\nboot_id=legacy-boot\naction=hibernate\n' > "$legacy/metadata.txt"
    cp "$legacy/metadata.txt" "$legacy_complete/metadata.txt"
    printf 'phase=post\n' >> "$legacy_complete/metadata.txt"
    ${hook} boot
    test -e "$legacy/previous-boot-collected"
    test ! -e "$legacy_complete/incomplete.txt"

    # Normal cycles are bounded to 40 retained completed events.
    for iteration in $(seq 1 43); do
      ${hook} pre suspend
      ${hook} post suspend
    done
    test "$(find "$state" -mindepth 1 -maxdepth 1 -type d | wc -l)" -le 41
    test -d "$retry_event"

    # Byte and age limits prune completed evidence independently of count.
    retention_state="$TMPDIR/retention-state"
    retention_run="$TMPDIR/retention-run"
    KEYSTONE_POWER_EVENT_ROOT="$retention_state" KEYSTONE_POWER_EVENT_RUN_ROOT="$retention_run" ${hook} pre suspend
    large_event="$(cat "$retention_run/current-suspend")"
    KEYSTONE_POWER_EVENT_ROOT="$retention_state" KEYSTONE_POWER_EVENT_RUN_ROOT="$retention_run" ${hook} post suspend
    dd if=/dev/zero of="$large_event/payload" bs=1024 count=16 status=none
    KEYSTONE_POWER_EVENT_ROOT="$retention_state" KEYSTONE_POWER_EVENT_RUN_ROOT="$retention_run" KEYSTONE_POWER_EVENT_MAX_KIB=8 ${hook} pre suspend
    test ! -d "$large_event"
    recent_event="$(cat "$retention_run/current-suspend")"
    KEYSTONE_POWER_EVENT_ROOT="$retention_state" KEYSTONE_POWER_EVENT_RUN_ROOT="$retention_run" ${hook} post suspend
    touch -d '32 days ago' "$recent_event"
    KEYSTONE_POWER_EVENT_ROOT="$retention_state" KEYSTONE_POWER_EVENT_RUN_ROOT="$retention_run" ${hook} pre suspend
    test ! -d "$recent_event"

    # Diagnostic I/O failures must not block a sleep transition. A regular
    # file cannot contain event directories, forcing the recorder's writes to
    # fail while its systemd-sleep exit status remains successful.
    blocked="$TMPDIR/blocked-state-root"
    touch "$blocked"
    KEYSTONE_POWER_EVENT_ROOT="$blocked" ${hook} pre suspend 2>/dev/null

    # A hung source cannot accumulate per-file timeouts and hold up sleep.
    slow_busctl="$TMPDIR/slow-busctl"
    printf '#!${pkgs.bash}/bin/bash\nsleep 30\n' > "$slow_busctl"
    chmod +x "$slow_busctl"
    started="$(date +%s)"
    KEYSTONE_POWER_EVENT_ROOT="$TMPDIR/slow-state" \
      KEYSTONE_POWER_EVENT_RUN_ROOT="$TMPDIR/slow-run" \
      KEYSTONE_POWER_EVENT_BUSCTL="$slow_busctl" \
      KEYSTONE_POWER_EVENT_TIMEOUT_SECONDS=1 \
      ${hook} pre suspend
    elapsed="$(( $(date +%s) - started ))"
    test "$elapsed" -le 3
    # Slow post diagnostics must not classify a successful sleep as unfinished.
    timed_event="$(cat "$TMPDIR/slow-run/current-suspend")"
    KEYSTONE_POWER_EVENT_ROOT="$TMPDIR/slow-state" \
      KEYSTONE_POWER_EVENT_RUN_ROOT="$TMPDIR/slow-run" \
      KEYSTONE_POWER_EVENT_BUSCTL="$slow_busctl" \
      KEYSTONE_POWER_EVENT_TIMEOUT_SECONDS=1 \
      ${hook} post suspend
    test -e "$timed_event/completed"

    touch "$out"
  ''
