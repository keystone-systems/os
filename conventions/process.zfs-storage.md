# Convention: ZFS Storage (process.zfs-storage)

## OpenEBS LocalPV

1. Deployments MUST provision ZFS LocalPV through `zfs.csi.openebs.io` and
   declare their encrypted parent datasets and node topology downstream.
2. Use `*-nvme` for active workspace data and `*-hdd` for bulk archives.
   Both use `fstype: zfs` and `shared: "yes"`. LocalPV remains node-local.
3. Use `*-nosnap-ext4` for ext4-formatted zvols, such as VM disk storage
   and nested Kubernetes state. Set `volblocksize: 16k`, `fstype: ext4`,
   and `WaitForFirstConsumer`. Place these volumes under a dataset excluded
   from scheduled snapshots. Raw block claims use `volumeMode: Block`.
4. For analytics or development workstations, restore a compatible
   `VolumeSnapshot` into a clone PVC and mount it with
   `volumeMounts[].readOnly: true`. Limit workload access to the clone and
   schedule the workload where the CSI volume is accessible.

## Credstore and operator unlock

1. Use [ks-init-credstore.sh](../scripts/ks-init-credstore.sh) to initialize
   a LUKS2 credstore zvol and a ZFS encryption root in an imported pool.
   Run the dry run first. Preserve the passphrase and enroll recovery,
   TPM2, or a FIDO2 YubiKey as required by the host policy. The downstream
   boot service mounts the credstore at the configured runtime path,
   loads the ZFS key, then unmounts and closes the credstore.
   For a custom dataset name, configure `encryptedDataset` and `keyFile`
   in `keystone.os.storage.encryptedPools` to match `<pool>/<dataset>` and
   `zfs-<pool>-<dataset>.key`.
2. For an audited Kubernetes unlock (the scoped alternative to an
   administrator's `sudo kubectl`), authenticate the operator through
   Kanidm with YubiKey WebAuthn and use short-lived OIDC credentials to
   trigger a namespaced, RBAC-gated unlock Job. Scope privileges and
   dataset/device access to the approved workload.
3. Authenticate the Job's dedicated ServiceAccount to OpenBao with a
   scoped policy. Gate key release on separate operator approval or
   operator delivery of a short-lived, single-use wrapped response.
   Keep ZFS/LUKS key material in a RAM-backed volume such as
   `emptyDir: { medium: Memory }`. Remove the temporary key files after
   loading the ZFS key or opening LUKS read-only. Explicitly unmount
   consumers and unload keys or close mappings at the end of the session.
   Kubernetes Job TTL only removes Job resources.
4. Record the operator, target, and outcome through identity, Kubernetes,
   OpenBao, and data provenance audit logs. Keep raw keys out of Kubernetes
   Secrets, manifests, scripts, and logs.

## Monitoring

1. Apply [keystone-zfs-alerts.yaml](../dashboards/keystone-zfs-alerts.yaml)
   with the deployment's PrometheusRule selector. Pool capacity alerts
   use the exporter-provided `instance` and `pool`.
2. To enable missing-target and backup coverage alerts, publish the
   following expected series with value 1 and labels matching the scraped
   metrics. Maintain this inventory independently of the scrapes it checks.

   | Series | Required labels |
   | --- | --- |
   | `zfs:backup_expected_zrepl_daemon` | `instance`, `daemon` |
   | `zfs:backup_expected_zrepl_job` | `instance`, `daemon`, `zrepl_job` |
   | `zfs:backup_expected_inventory_target` | `instance` |
   | `zfs:backup_expected_replica_dataset` | `instance`, `dataset` |

3. Scrape zrepl as `job="zrepl"` and publish
   `zfs_backup_inventory_last_success_timestamp_seconds` per receiver.
   Export received snapshot timestamps as `zfs_dataset_creation_timestamp`
   with `type="snapshot"` and `name="<dataset>@<snapshot>"`. Replica
   alerts require a fresh inventory from the same instance.

## References

- [Downstream storage class definitions](https://git.ncrmro.com/ncrmro/ks-config/src/branch/main/k8s-cluster/resources/storage-classes.yaml)
- Pensieve legacy extraction and workstation design, local draft at `~/repos/ncrmro/data-lake.worktrees/pensieve-setup/docs/pensieve-legacy-extraction.md`
