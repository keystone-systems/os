---
type: feat
scope: storage
title: Auto-unlock optional encrypted ZFS pools on udev hot-plug reconnect
---

- Added udev `ENV{SYSTEMD_WANTS}` hot-plug rules for `optional = true` `keystone.os.storage.encryptedPools` with `conditionPathExists` so reconnecting a removable/external HDD array automatically imports, unlocks via TPM2, mounts children, and refreshes `keystone-trust-collector.service`.
- Set `RemainAfterExit = !pool.optional` so optional pool unlock services can re-run cleanly on subsequent reconnects.
