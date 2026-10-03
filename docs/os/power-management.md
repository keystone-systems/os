# Power management

## Watchdog recovery

With `keystone.os.enable`, hosts whose `keystone.os.hostKind` is `server` or
`workstation` request a five-minute systemd runtime watchdog timeout. Laptops
retain the upstream default and can opt in with the native setting below.
When Keystone OS is disabled, this module leaves the watchdog setting unchanged.

Systemd regularly feeds an available watchdog. If it stops doing so, the
watchdog can reset a frozen machine. Five minutes allows time for a transient
stall to clear while bounding unattended downtime; it is a Keystone policy,
not an industry standard. This does not detect a router or Tailscale outage
while systemd remains responsive, and an abrupt reset can lose in-progress work.

The default applies to physical and virtual hosts. Without an accessible
watchdog device it provides no protection; Keystone does not load `softdog`
as a fallback. A virtual watchdog depends on a working hypervisor, and its
expiry action is configured outside the guest. Verify that the provider or
hypervisor resets the guest rather than pausing or powering it off.

Host configuration can override the timeout or select a device using native
NixOS options:

```nix
systemd.settings.Manager = {
  RuntimeWatchdogSec = "5min"; # Also opts a laptop in; use "0" to disable.
  WatchdogDevice = "/dev/watchdog0"; # Optional explicit device selection.
};
```

The requested timeout may differ from the effective timeout because of device
limits. After activation, inspect the manager, journal, and sysfs readback:

```sh
systemctl show --property=RuntimeWatchdogUSec --property=WatchdogDevice
journalctl -b _PID=1 --grep='[Ww]atchdog'
for device in /sys/class/watchdog/watchdog*; do
  [ -d "$device" ] || continue
  printf '%s\n' "$device"
  for field in identity state timeout; do
    if [ -r "$device/$field" ]; then
      printf '%s: ' "$field"
      cat "$device/$field"
    fi
  done
done
```

Confirm the selected device reports `active` and check its effective `timeout`
in seconds. Missing or unreadable attributes leave that part unverified. Read
sysfs attributes rather than opening `/dev/watchdog*`, which can arm a device
or interfere with systemd's ownership. These checks establish configuration
and active state, not successful recovery from an actual freeze. Expiry tests
require a planned interruption; this default does not configure crash dumps.

## Suspend diagnostics

Keystone laptops can opt in to persistent suspend diagnostics:

```nix
keystone.os.power.debug.enable = true;
```

When enabled, Keystone sets `/sys/power/pm_debug_messages` and
`/sys/power/pm_print_times` to `1` after boot when those files are writable.
It runs a root-owned `systemd-sleep` hook before and after every
sleep operation. The hook MUST NOT prevent suspend, resume, or hibernation if
diagnostic collection fails.

Each operation creates a root-only directory below
`/var/lib/keystone/power-events/`. The pre-sleep snapshot is written before
the machine enters sleep, and can survive a forced reboot once the writes reach storage. A
normal resume adds an `after/` snapshot to the same directory. The hook has a
five second collection limit, plus one second to kill a stuck worker. A
separate boot service collects the previous boot's journal and a bounded copy
of live and archived pstore for an event with no recorded return. It labels that event
**incomplete**: a missing post snapshot alone does not prove a crash. A
same-boot service restart does not trigger this collection. Failed journal
collection can be retried by restarting the boot service or on the next boot.

Snapshots include:

- `pm_wakeup_irq` and its matching `/proc/interrupts` entry
- all `/sys/power/suspend_stats` values
- AMD PMC S0ix, firmware, and idle-mask diagnostics when available
- kernel wakeup sources and ACPI interrupt counters
- login1 and ACPI lid/dock state
- AC adapter and battery uevents
- PCI and USB devices whose `power/wakeup` value is `enabled`
- memory and swap totals, BIOS version and date
- recent Framework EC console, uptime, and version when Framework DMI, a
  `cros_ec` device, and the packaged `framework_tool` are available

This option records wake configuration. It does not enable or disable a PCI,
USB, or ACPI wake source. Completed events are retained for up to 30 days,
40 events, and 64 MiB in total; the newest unfinished event is protected from
pruning and is additional to that budget. Existing incident evidence is preserved. Individual snapshot files, journal capture, and pstore copies are
size limited. All evidence is root-only under `/var/lib/keystone/power-events/`.

On a Keystone Hyprland desktop, the same switch also enables the optional
`keystone-hyprland-power-log` user service. It follows the existing compositor
log using filesystem notifications and forwards bounded records into the
persistent journal, under the host's existing journal retention limits:

```sh
journalctl --user -u keystone-hyprland-power-log -b -1
```

It records only logs Hyprland already emits. Sleep hooks have a finite timeout,
but kernel reads stuck in uninterruptible I/O can exceed it. Hard power loss
can still lose buffered evidence. These diagnostics do not prevent a hang.

## Closed-lid early wakes

On laptops with `keystone.os.power.suspendThenHibernate.enable`, Keystone MUST
re-check login1 after the complete suspend-then-hibernate operation finishes.
If the lid remains closed and the host is verifiably undocked, it MUST
immediately hibernate. An open lid, a docked host, or an unreadable lid/dock
state MUST remain awake.
