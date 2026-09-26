# Power management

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
