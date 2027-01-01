---
title: Thinking About Data and Storage
description: How Keystone OS protects data across physical disks, ZFS pools, snapshots, zvols, and zero-key off-site replication
---

# Thinking About Data and Storage

What happens if you accidentally delete a family photo, a hard drive stops working, or your home server is stolen? Each problem needs a different kind of protection. A mirror survives a dead drive but faithfully mirrors an accidental delete; a local snapshot rewinds a bad delete but vanishes if the machine burns down; an off-site copy survives a house fire but exposes your files unless it is locked without giving the remote machine your key.

Follow one photo below to see what you can recover, when you can recover it, and which secrets you must keep safe.

---

## Part 1: How to Think About Your Data

*If you own a Keystone home server, you can read this section out of curiosity and stop here—you never need to open a terminal or configure storage yourself.*

### What happens to one family photo?

*Each protection below applies only when that layer is configured for your hardware and photo folder—a single-drive machine or a folder outside the snapshot policy does not gain mirrors, snapshots, or off-site copies automatically. Before relying on any layer, check your server's health status to confirm your drive layout, recent snapshot age, and backup status.*

1. **You save it *(when stored on an encrypted pool)*.** Your phone sends the photo to your home server, which writes it onto encrypted storage. If someone unplugs a drive and carries it out of your house, the disk contains unreadable scrambled data.
2. **You accidentally delete it *(when automatic snapshots are enabled for your photo folder)*.** Automatic **snapshots** act like read-only, point-in-time bookmarks of your storage. Deleting the photo removes it from today's view, but an earlier snapshot still holds the original copy until that snapshot ages out.
3. **A hard drive dies *(on a two-drive mirror or multi-drive parity pool)*.** A **mirror** keeps matching copies on two drives: if one drive fails, the other still has your photo and your server keeps running while you replace the bad drive. Larger multi-drive layouts use parity to survive one or two failed drives depending on how the pool is built. *(A single-drive machine cannot survive losing its only drive.)*
4. **The entire home server is lost to fire, flood, or theft *(requires configured off-site backup — off by default)*.** Neither mirrors nor local snapshots survive losing the whole box. **If you set up off-site backup** with **two Keystone NASes** (one at home and a second portable box at a family member's house), you can plug both boxes into your home network once to load terabytes of family photos at full local speed (**sneakernet**), then carry the second box to its off-site home. Once replication is active, only the tiny encrypted changes travel over a private connection—and the second box stores and checks them without ever knowing your key. If you import a huge batch of new photos or videos later, you can bring the second box back for a fast local catch-up anytime. *(Today an operator configures off-site replication declaratively; browser-guided opt-in setup for home NAS appliances is **planned**. Until off-site replication is explicitly configured and verified, no off-site copy exists. Protection extends only through the last successful transfer; cloud storage requires a separately configured encrypted backup.)*
5. **You recover on new hardware *(requires both an active off-site copy and your offline recovery key)*.** You plug in a replacement machine, pull down the encrypted off-site copy, unlock it with your **recovery key**—kept separately from the home server itself—and verify that an original photo opens cleanly.

### Why not protect everything the same way?

Contrast that family photo with a **temporary download** or a **reusable software cache**. If a cache disappears, the computer simply downloads it again. Keeping long-lived snapshots of temporary files does not make your system safer—it holds onto deleted temporary data until those snapshots expire, quietly filling your drives.

Good storage design separates **irreplaceable data** (family photos, personal documents, databases, authoritative source repositories) from **reproducible or temporary data** (caches, temporary uploads, partial downloads).

### The failure-domain checklist

Every layer protects against one kind of failure and leaves a clear gap:

| Protection | What it survives | What it does **not** survive |
| --- | --- | --- |
| **Mirror / parity layout** | Failed physical drives within the layout's limit (a two-drive mirror survives one dead drive; a single-drive pool survives zero) | Accidental deletion, ransomware, pool loss, fire or theft |
| **Local snapshot** | Accidental deletion, bad software upgrades, short-term rollback | Loss of the drive or pool holding the snapshots; an attacker with root access on the host (who can delete snapshots) |
| **Second-pool replication** | Failure of the source pool, up to the last completed transfer | Fire, theft, or surge hitting the whole machine; writes made since the last transfer |
| **Encrypted off-site copy** | Loss of the entire machine or home | Lost recovery keys, stalled transfers, untested restore procedures |
| **Verified restore drill** | Proves your recovery key and backup actually work together | Changes made after the test |

> **The fast-drive write window:** On a home server with one fast drive for active work and a mirrored bulk-storage pool beside it, a newly saved file on the single fast drive is vulnerable to that drive failing until a copy reaches separate media (with default hourly replication, up to one hour of writes). A snapshot on that same single drive gives you rollback, not drive-failure protection.

### What a Keystone home server checks for you

- **Drive and pool health:** The reference setup checks whether drives report problems and whether your storage has lost protection. A complete household health check should also show backup age, remaining battery time during a power cut, drive wear, and internet connectivity. Missing readings mean **"unknown,"** never "healthy." Battery alerts and off-site recovery still need automated verification on the appliance.
- **Snapshots match data importance (when configured):** In Keystone's reference dataset policy, durable personal data is assigned automatic rolling snapshots while temporary caches and scratch areas are excluded so short-lived files do not pin disk space. Verify that your photo folder is included in your active snapshot schedule rather than assuming coverage.
- **Off-site transfers stay off by default:** For a home appliance owner, no personal data leaves your home network unless you explicitly enable and consent to an off-site destination in browser settings *(browser consent flow: planned)*.
- **Verify before relying on backups:** Before trusting any protection, confirm that your storage pool shows healthy redundant drives (if you bought a multi-drive box), that snapshot and off-site transfer ages are current, and that you have tested your offline recovery key.

*Home server owners can stop here. Everything below is required reading for founders, contributors, and design partners building or operating Keystone.*

---

## Part 2: Storage Primitives — Block, Filesystem, and Object

*Companion guide:* Once you finish this host-layer guide, read [Keystone Services: Storage Architecture](https://git.ncrmro.com/ks/services/src/branch/main/docs/storage.md) for Kubernetes persistent volumes, RustFS object storage, Forgejo split storage, and multi-node Ceph.

Every storage layer in Keystone is built from three abstractions:

| Abstraction | What the consumer sees | Best fit | Keystone examples |
| --- | --- | --- | --- |
| **Block storage** | A raw sequence of numbered sectors (like an unformatted hard drive) | Virtual machine disks, LUKS encrypted containers, distributed storage backends (Ceph BlueStore) | Physical NVMe/HDDs, ZFS **zvols** (`rpool/credstore`, `REQ-034` VM disks) |
| **Filesystem (POSIX)** | Directories, files, permissions, atomic renames, hardlinks | Operating system root, databases, Git repositories, shared photo/media libraries | ZFS **datasets** (`zfs_fs`), OpenEBS ZFS LocalPV, Tailnet NFS exports |
| **Object (blob) storage** | Buckets and keys accessed over HTTP (S3 API) with quotas and lifecycle rules | Large binary artifacts, container/Nix caches, static web bundles, Parquet data lakes, app uploads | **RustFS** (single-node on ZFS at Rung 1; multi-node distributed at Rung 2) and **Ceph RGW** (Rung 2) |

*(In Keystone's durability ladder, **Rung 0** is local Compose development, **Rung 1** is a single-node NAS or server backed by ZFS, and **Rung 2** is a multi-node distributed storage cluster.)*

### How Keystone stacks them

```mermaid
flowchart TD
  Disks["Physical disks (NVMe + HDD mirrors / RAIDZ)"] --> Pool["ZFS Pool (rpool + data pool)"]
  Pool --> FS["ZFS Datasets (POSIX filesystems)"]
  Pool --> Zvol["ZFS Zvols (block devices)"]

  FS --> Host["Host OS & Tailnet NFS (shared media)"]
  FS --> LocalPV["Kubernetes PVCs (OpenEBS ZFS LocalPV)"]
  LocalPV --> RustFS["Single-node RustFS (S3 object store)"]

  Zvol --> Credstore["LUKS2 Credstore (/dev/zvol/.../credstore)"]
  Zvol --> VMs["Rootless Workstation VMs (REQ-034)"]

  Disks -.->|"Rung 2 multi-node (bypasses ZFS)"| Ceph["Ceph BlueStore / Distributed RustFS"]
```

### Datasets vs. Zvols

A ZFS pool combines raw disks into one checksummed capacity pool (with whatever redundancy the vdev layout provides—single-drive pools have checksums and snapshots but zero drive-failure tolerance; two-drive mirrors survive one failed drive; RAIDZ2 survives two) and carves two primitives out of it:

- **ZFS datasets (`zfs_fs`)** are POSIX filesystems. They are Keystone's default for almost everything: NixOS root, home directories, databases, Forgejo repositories, Immich photo libraries, and single-node RustFS backends. Each dataset tunes its own `recordsize` (`8k`–`16k` for Postgres, `128k` for general data, `1M` for media/large objects), `compression` (`zstd` or `lz4`), quota, and snapshot policy without repartitioning disks.
- **ZFS zvols (`zfs_volume`)** are virtual block devices exposed at `/dev/zvol/<pool>/<name>`. Keystone uses zvols deliberately for two block-native jobs:
  1. **Encrypted keystores (`<pool>/credstore`):** A small LUKS2-formatted zvol unlocked via TPM 2.0, FIDO2 YubiKey, or a human recovery key. At boot, Keystone opens the zvol, loads the raw ZFS encryption key for `<pool>/crypt`, and immediately unmounts and detaches the LUKS container (`modules/os/zfs-encrypted-pools.nix`).
  2. **Rootless workstation VMs ([REQ-034](../specs/REQ-034-rootless-zvol-workstation-vms.md)):** Sparse raw block devices under `rpool/crypt/vms/users/<user>/<vm>/disk0`, passed directly to `qemu:///session` with `cache=none`, `io=native`, and `discard=unmap`—giving VMs copy-on-write checkpoints without qcow2 double-journaling or privileged daemons. Checkpoints are **local only**: the `vms` subtree is `ephemeral` class and is never replicated, so anything stored only inside a VM is lost with the pool.

> **Failure-domain warning:** Creating multiple datasets or zvols on the *same* ZFS pool isolates quotas, mount boundaries, and snapshot schedules—it does **not** create independent hardware failure domains.

---

## Part 3: Why OpenZFS (and Other Modern Filesystems)

Keystone OS standardizes on **OpenZFS** for host pools (`rpool` for the OS and a separate data pool such as `ocean` or `lake` for bulk storage) because it unifies volume management, checksumming, snapshots, native encryption, and zero-key replication in one battle-tested layer *(comparison as of 2027-01)*.

| Filesystem | Checksums & self-healing | Integrated RAID / mirrors | CoW snapshots & incremental send | Zero-key encrypted raw send | Native block volumes | Keystone stance |
| --- | --- | --- | --- | --- | --- | --- |
| **OpenZFS** | End-to-end data + metadata; automatic repair on mirror/RAIDZ scrub | Mature mirrors, RAIDZ1/2/3 | Mature (`zfs send`/`receive`, `zrepl`) | **Yes** (`zfs send -w` / `send.encrypted = true`) | **Yes** (zvols) | **Default** for `rpool` and data pools. Honest costs: out-of-tree Linux kernel module ([ZFS Kernel Compatibility](zfs-kernel-compatibility.md)), and native encryption with raw send/receive has a history of upstream bug reports (*Component: Encryption*), so Keystone pins versions and requires restore drills (`REQ-033.17`). |
| **Btrfs** | Data + metadata checksums; self-healing on RAID1/RAID10 | Mature single/RAID1/RAID10; RAID5/6 write-hole caveats | Mature (`btrfs send`/`receive`) | No native filesystem encryption (relies on LUKS underneath, so send requires plaintext access) | No native zvol equivalent (swap/loop files) | Viable Linux CoW filesystem, but lacks native zero-key encrypted send and mature parity RAID. |
| **bcachefs** | Data + metadata checksums; multi-device replication | Multi-device replicas & erasure coding (evolving) | Snapshots yes; **no send/receive** | Native ChaCha20-Poly1305 encryption, but no replication stream | No native zvol equivalent | Removed from mainline Linux in 6.18 (now out-of-tree/DKMS); not evaluated for fleet storage custody. |
| **ext4 / XFS** | Metadata checksums only (no silent-bitrot data self-healing) | None (requires LVM / `mdraid` / hardware RAID below) | None natively (requires LVM thin snapshots) | None (relies on `dm-crypt`/LUKS below) | Consumes block devices; does not expose them | Used selectively *above* a block device when CoW overhead is unwanted (for example, `*-nosnap-ext4` zvol PVCs, inside VM disks, or formatting dedicated drives beneath distributed RustFS at Rung 2). |

Keystone does not claim OpenZFS is fastest at every microbenchmark. It chooses OpenZFS because **silent corruption detection, instant CoW rollback, thin zvols, and zero-key encrypted replication** eliminate entire classes of operational failure for a single operator or household.

---

## Part 4: Snapshots Over Time and Dataset Classes

### How Copy-on-Write snapshots consume space

When ZFS takes a snapshot, it does not copy files—it freezes the current tree of block pointers. Taking a snapshot is near-instant and initially uses almost zero extra space. As files are modified or deleted afterward, ZFS writes new blocks elsewhere and **retains the old blocks until every snapshot referencing them is destroyed**.

That single property drives Keystone's strict separation of durable vs. ephemeral datasets:

- **Durable datasets (`system`, `state`, `critical-state`):** Registered in `keystone.os.storage.zfs.datasets` ([REQ-033](../specs/REQ-033-zfs-dataset-registry-and-zrepl.md)). Default local retention is `24x1h | 7x1d | 4x7d | 6x30d`. Durable NVMe source pools that replicate hourly to a receiver holding the `REQ-033.12` default (`24x1h | 30x1d | 12x30d`) may shorten local NVMe retention to `24x1h | 7x1d` to preserve flash headroom.
- **Excluded datasets (`cache`, `ephemeral`, `log`):** Never snapshotted or replicated. Putting `/var/lib/kubelet`, `<pool>/crypt/kube-pv-nosnap`, `<pool>/scratch/incomplete`, and `rpool/crypt/vms` in excluded classes guarantees that container image layers, partial downloads, upload staging, and disposable VM churn free their blocks immediately upon deletion.
- **Key escrow (`key-escrow`):** Handled only by its dedicated credstore stream, never mixed into regular data jobs.

### Pool topology and hardware hygiene

- **Pool naming:** The OS root pool is always `rpool`. Secondary data pools (such as a 2-bay NAS mirror or multi-bay RAIDZ2 array) are declared declaratively with `ashift = "12"` (4 KiB sector alignment) and stable `/dev/disk/by-id/*` paths—see [NAS Disk Layout](network_attached_storage.md).
- **Compression & `atime`:** Managed datasets default to `atime=off`, using `zstd` for OS, database, and raw-archive datasets and `lz4` for pre-compressed blobs, caches, and object stores (`REQ-033.4`).
- **Scrubs & SMART:** Periodic `zpool scrub` verifies every block against the checksum in its parent block pointer and repairs mismatches from a redundant copy before silent rot accumulates across a stripe. SMART (drive self-reporting) monitoring runs alongside it.

---

## Part 5: Sending Data Without the Key Itself

Client-side backup tools like `restic` and `borg` already encrypt before upload, but they must `stat` the entire filesystem tree and re-chunk changed files on every run, and they capture a live filesystem rather than an atomic point in time.

OpenZFS native encryption avoids both trade-offs via **raw encrypted incremental replication** (`zfs send -w`), managed declaratively across Keystone hosts by `zrepl` 0.7.0 ([REQ-033](../specs/REQ-033-zfs-dataset-registry-and-zrepl.md)):

1. **Block-level incremental diff — sneakernet, fleet-to-fleet Tailscale, or both:** Because ZFS tracks the exact transaction group (`txg`) of every block, sending the difference between `snapshot_A` and `snapshot_B` streams only the blocks that changed from an atomic snapshot without walking the tree—and **the transport does not matter**:
   - **Local pool-to-pool:** NVMe → HDD mirror over local transport on the same host.
   - **Sneakernet initial seed (or big catch-up):** Plug a portable off-site NAS or encrypted drive in locally over LAN/USB to stream terabytes of initial ciphertext at full wire/disk speed instead of saturating residential upload bandwidth for weeks.
   - **Fleet-to-fleet Tailscale deltas:** Move the receiver off-site; `zrepl` pulls only the tiny changed encrypted blocks hourly over private Tailscale (`tailscale0`) with zero inbound router ports.
   - **Combine both freely:** After a multi-terabyte media import or an extended outage, bring the portable receiver back for a local catch-up delta, then plug it back in off-site—incremental replication resumes seamlessly from the same common snapshot lineage.
2. **Keyless receiver:** With `send.encrypted = true`, ZFS transmits the encrypted blocks, authentication tags (MACs), and wrapped key material directly from disk. The receiving host verifies stream integrity and can even `zpool scrub` the replica **without ever holding the unlocking passphrase or raw key**.
3. **Skip redundant compression on the wire:** Because raw encrypted blocks are already compressed (by ZFS before encryption) and encrypted (incompressible ciphertext), replication streams should not re-compress them (`syncoid --compress=none` for ad-hoc peers; `zrepl` streams raw blocks directly). Likewise, applications writing to ZFS do not need to pre-compress files—ZFS compresses blocks transparently at rest (`zstd`/`lz4`), and at the web edge Envoy Gateway compresses HTTP responses (`Zstd`/`Brotli`/`Gzip`) faster than app-level compression.
4. **Why LUKS-under-ZFS cannot do this:** Full-disk LUKS underneath an unencrypted ZFS pool protects powered-off drives, but once the machine is running ZFS sees plaintext. Sending a dataset off-site from a LUKS-only pool would transmit plaintext unless re-encrypted in another layer. Native ZFS encryption under `<pool>/crypt` keeps ciphertext intact end-to-end.

### What is hidden vs. what is visible to the receiver

Be exact about the privacy boundary of raw ZFS replication:

- **Hidden from the receiver:** All file contents, directory/file names inside the encrypted dataset, and file-level metadata. Without your unlocking key, the receiver cannot mount or read the dataset.
- **Visible to the receiver:** Dataset and snapshot names and hierarchy (e.g., `ocean/replicas/workstation/rpool/crypt/home`), snapshot timing and frequency, **all property names and values** (including user properties such as `org.openzfs.systemd:*`), exact stream and delta sizes, and block counts/sizes (which can leak approximate file sizes and churn patterns).

### Operational rules and key escrow

- **Two distinct `zrepl` streams (`REQ-033.8`–`REQ-033.9`):**
  - Native-encrypted descendants below `<pool>/crypt` use opt-out selection (`<pool>/crypt< = true`, excluding `cache`, `ephemeral`, and `log` subtrees) with `send.encrypted = true`. Dynamically provisioned encrypted PVCs inherit backup coverage automatically without hardcoding PVC UUIDs.
  - The `rpool/credstore` LUKS2 zvol uses a separate job with `send.raw = true` and `encrypted = false`; its confidentiality comes from its inner LUKS2 container, not ZFS native encryption. Secondary-pool credstores (e.g., `ocean/credstore`) are **not** replicated; because the LUKS recovery credential unlocks the credstore rather than being the ZFS wrapping key itself, recovering an off-site replica of a secondary pool after losing the source host requires **independently escrowing the actual ZFS wrapping key for `<pool>/crypt` (or an offline copy of `<pool>/credstore` plus its LUKS recovery credential)** and proving that restore drill without the source machine.
- **Pull-based receiver protection (`REQ-033.10`, `REQ-033.13`):** Receivers pull from sources and own their own pruning schedule. A compromised source machine cannot reach over and delete historical snapshots on the receiver (though newly corrupted or encrypted writes on the source will still replicate as new snapshots until you notice and roll back).
- **Non-mounting receivers & lineage safety (`REQ-033.19`):** Receivers mark replicated datasets `org.openzfs.systemd:ignore=on` and never mount them. Raw receives preserve source `compression`, `recordsize`, and encryption lineage; mixing raw and non-raw receives—or manually pruning the common snapshot/bookmark cursor—breaks future raw incrementals. Note also that `zfs change-key` only replaces the wrapping key (re-wrapping the master key); existing data blocks are not re-encrypted, so anyone holding an old raw stream and the old passphrase can still decrypt it.
- **The key chain & independent escrow (`REQ-033.16`):** Trace the full unlock chain: **human recovery key / YubiKey (or TPM 2.0) → LUKS2 `credstore` zvol → ZFS wrapping key → encrypted `<pool>/crypt` datasets**. TPM-only keys die with the motherboard. An off-site raw replica is cryptographically useless if its unlocking key exists only inside the source machine's TPM or OpenBao instance. Every LUKS container and ZFS encryption root MUST have a human recovery credential stored independently of the source host—and you MUST prove a decrypt-and-restore drill on a separate machine before relying on the backup. See [TPM 2.0 & Secure Boot Onboarding](tpm-enrollment.md).

---

## Part 6: Where OS Storage Meets Services (and Physical Edge Isolation)

### Status labels used in this guide

- **Implemented / tested:** Built into `ks/os` modules and covered by evaluation or VM tests.
- **Documented contract:** Normative policy in `ks/services` conventions or specs; fleet overlays supply live instances.
- **Lab-verified:** Exercised in a local Compose or disposable twin fixture, not yet promoted as production acceptance.
- **Proposed:** Unrolled ADR design (`ADR 0006` K8s placement).
- **Target:** Future multi-node architecture (Rung 2).

### Layer boundary

`ks/os` stops at the host boundary: physical disks, LUKS2/TPM2 unlock, ZFS pools, classed datasets, zvols, and `zrepl` replication. Once a host runs Kubernetes (`ks/services`), workloads consume that substrate through storage classes, object stores, or—at multi-node scale—distributed storage engines:

| Layer | Owner | Consumes | Exposes | Status |
| --- | --- | --- | --- | --- |
| **Host ZFS (`rpool` + data pool)** | `ks/os` | Raw physical disks | Encrypted POSIX datasets + block zvols | **Implemented / tested** |
| **OpenEBS ZFS LocalPV & Tailnet NFS** | `ks/services` + fleet overlay | Host ZFS parent datasets (`kube-pv`, `kube-pv-nosnap`, `shared/media`) | Kubernetes PVCs, CoW dev clones, shared media mounts | **Documented contract** |
| **Single-node RustFS (Rung 1)** | `ks/services` | OpenEBS LocalPV PVCs (`*-nvme`, `*-hdd`, `*-nosnap`) | S3 object API, prefix jails, hot→cold ILM | **Documented contract** (4-domain fleet); **Lab-verified / Proposed** (ADR 0006 Compose / NAS K8s) |
| **Distributed RustFS / Ceph via Rook (Rung 2)** | `ks/services` | Dedicated raw disks (Ceph BlueStore) or formatted raw disks per node (distributed RustFS) — **bypasses ZFS** | Multi-node erasure-coded S3 / RBD / CephFS | **Target (Rung 2)** |

### Physical Edge vs. Foundry separation (3-machine fleet topology)

In a full sovereign fleet, three machines hold distinct roles: the **home server** holds primary data, a **portable off-site NAS** receives encrypted ZFS replicas, and a **small cloud relay** coordinates private tailnet connectivity and DNS without storing family files (and without requiring inbound home-router ports).

Keep hardware life-support—power/UPS, disks, ZFS pool health, router connectivity, and off-site backup freshness—on a separate **Physical Edge** dashboard and alert route from **Foundry** compute (Forgejo, CI runners, and GPU workloads) so a Foundry outage or deployment change never silences hardware alerts.

Read the companion guide **[Keystone Services: Storage Architecture](https://git.ncrmro.com/ks/services/src/branch/main/docs/storage.md)** for the complete substrate matrix (`raw disks` vs. `ZFS datasets` vs. `zvols`), RustFS hot/cold ILM and erasure coding, Forgejo split-storage mount boundaries, and Ceph BlueStore trade-offs.

---

## Related Documentation

- [NAS Disk Layout & Disko Examples](network_attached_storage.md) — Declarative multi-disk pool and dataset configuration
- [REQ-033: ZFS Dataset Registry & zrepl Replication](../specs/REQ-033-zfs-dataset-registry-and-zrepl.md) — Normative dataset classes, opt-out replication, and receiver rules
- [REQ-034: Rootless Zvol-Backed Workstation VMs](../specs/REQ-034-rootless-zvol-workstation-vms.md) — Delegated sparse zvols for `qemu:///session`
- [TPM 2.0 & Secure Boot Onboarding](tpm-enrollment.md) — LUKS2 recovery keys, PCR postures, and unattended unlock
- [ZFS & Linux Kernel Compatibility](zfs-kernel-compatibility.md) — How Keystone validates OpenZFS across kernel upgrades
- [Keystone Services: Storage Architecture](https://git.ncrmro.com/ks/services/src/branch/main/docs/storage.md) — Kubernetes PVCs, RustFS durability ladder, Forgejo split storage, and Ceph
- [Primary Personas](../personas.md) & [Design Partners](../design-partners.md) — User 1 (Fleet Operator) and User 2 (NAS Appliance) contracts
- **Published Research (`ncrmro.com/research` — measured hardware experiments you can reproduce yourself):**
  - [A Fleet That Measures Its Own Office Noise: Presence-Gated Kueue Preemption & Consumer-Microphone Acoustics (`RQ-0232`)](https://ncrmro.com/research/quiet-office-fleet-acoustics-presence-preemption) — live office fan/drive acoustics and digital-presence workload deferral
  - [Offline Semantic Photo Indexes (`RQ-0132`)](https://ncrmro.com/research/offline-semantic-photo-indexes) — local-first family photo search and trip indexing on your own NAS
  - [Hardware-Rooted Four-Layer Trust for ZFS Native Encryption, LUKS2 Credstores, and Multi-Site TPM Quorum Unlock (`RQ-0253`)](https://ncrmro.com/research/zfs-luks-hardware-key-tpm-quorum-unlock)
  - [Cutting Fleet NVMe Write Amplification with zswap, ZFS ARC Bounds, Periodic TRIM, and RAM Write-Offload (`RQ-0143`)](https://ncrmro.com/research/fleet-zswap-arc-and-ram-write-offload)
