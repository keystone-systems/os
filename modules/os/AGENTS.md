# OS Module — Editing Guide (`modules/os/`)

This guide covers conventions for editing the OS module. For the full user-facing
reference (option schemas, examples, deployment patterns), see `docs/os/`.

## Storage (`storage.nix`)

ZFS with LUKS credstore is the primary pattern. Pool is **always** named `rpool`.

```nix
keystone.os.storage = {
  type = "zfs";  # or "lvm"
  devices = [ "/dev/disk/by-id/nvme-..." ];
  mode = "single";  # single, mirror, stripe, raidz1, raidz2, raidz3
  esp.size = "1G";
  swap.size = "8G";
  credstore.size = "100M";  # LUKS volume for ZFS encryption keys
  zfs = { compression = "zstd"; atime = "off";
          autoSnapshot = true; autoScrub = true; };
};
```

By default, Keystone leaves the ARC limit unset so OpenZFS uses its native
automatic sizing. Set `zfs.arcMax` only when a host needs an explicit cap.

**Boot sequence** (ZFS): Import pool → Unlock credstore (TPM or password) → Load ZFS key → Mount encrypted datasets.

**LVM alternative**: One LUKS container holds an ext4 root LV and an optional swap LV. It supports hibernation without a second unlock.

## Users (`users.nix`)

```nix
keystone.os.users.alice = {
  fullName = "Alice Smith";
  email = "alice@example.com";
  extraGroups = [ "wheel" "networkmanager" ];
  authorizedKeys = [ "ssh-ed25519 AAAAC3..." ];
  hashedPassword = "$6$...";          # mkpasswd -m sha-512
  terminal.enable = true;             # Full keystone.terminal environment
  desktop.enable = false;
  zfs = { quota = "100G"; compression = "lz4"; };
};
```

Users with `terminal.enable` get the full home-manager terminal environment.
Users with `desktop.enable` additionally get Hyprland.

## K3s (`k3s.nix`)

The host layer of a cluster node. Applications are scheduled by Kubernetes and
are not declared here.

```nix
keystone.os.k3s = {
  enable = true;
  role = "agent";            # or "server"
  serverHost = "ocean";      # hostname in keystone.hosts; agents only
  tokenFile = config.keystone.secrets.provided.k3s-agent-token.path;
  containerd = "embedded";   # "external" runs the host's containerd
};
```

The node address and the server address come from
`keystone.hosts`, looked up by `hostname`. Cluster ports open on `interface`
(default `tailscale0`) only. A server also opens the API port on `cni0`, so
pods can reach it.

Every K3s node with a ZFS root uses containerd's ZFS snapshotter, whether or
not it sets `keystone.os.k3s`. The module declares the snapshotter's dataset:
`rpool/crypt/k3s-snapshots` for embedded containerd, `rpool/crypt/containerd`
for external.

## Hypervisor (`hypervisor.nix`)

```nix
keystone.os.hypervisor = {
  enable = true;
  defaultUri = "qemu:///session";
};
```

Provides: OVMF (Secure Boot), swtpm (TPM 2.0 emulation), SPICE display, polkit rules
for `libvirtd` group. All `keystone.os.users` auto-added to `libvirtd` group.

## Hardware Keys (`../hardware-keys.nix`)

```nix
keystone.hardwareKeys.yubi-black = "12345";

keystone.hardwareKeyRegistrations.yubi-black = {
  owner = "alice";
  sshPublicKeys = [ "sk-ssh-ed25519@openssh.com AAAAC3..." ];
};

keystone.keys.alice.hardwareKeys.yubi-black = {
  publicKey = "sk-ssh-ed25519@openssh.com AAAAC3...";
  handleSource = ../hardware-keys/yubi-black;
};
```

The serial-driven module owns current hardware-key behavior. It authorizes the
registered public key for root SSH. It installs the local handle. It selects
the handle only when `ykman` reports the matching serial.

`modules/os/hardware-key.nix` and `nixosModules.hardwareKey` are compatibility
interfaces. Do not add new behavior to them.

**Services enabled**: pcscd and FIDO2 device access.
**Tools**: `ykman`, `age-plugin-yubikey`, `pam_u2f`, `yubico-piv-tool`.

See `docs/os/hardware-keys.md` for the enrollment workflow.

## Other OS Services

| Service          | Option                                 | Key Detail                               |
| ---------------- | -------------------------------------- | ---------------------------------------- |
| SSH              | `keystone.os.ssh.enable`               | No password auth, no root password login |
| Eternal Terminal | `keystone.os.services.eternalTerminal` | Port 2022, Tailscale-only                |
| AirPlay          | `keystone.os.services.airplay`         | Shairport Sync                           |
| systemd-resolved | `keystone.os.services.resolved`        | Required for Tailscale MagicDNS          |
| Containers       | `keystone.os.containers.enable`        | Podman + fuse-overlayfs for ZFS          |
| Tailscale        | `keystone.os.tailscale`                | VPN client                               |
| iPhone Tether    | `keystone.os.iphoneTether.enable`      | libimobiledevice + usbmuxd               |
| Ollama           | `keystone.os.ollama`                   | LLM runtime                              |

## Deployment Patterns

**Headless server**: `keystone.os.enable = true;` with `kind = "server"` in `mkSystemFlake`.

**Workstation**: `keystone.os.enable = true; keystone.os.users.alice.desktop.enable = true;`

**Applications**: Run them in Kubernetes. Do not add NixOS-native application modules here.

## Development and Testing

- `bash packages/ks/ks.sh --help` — run `ks` directly without rebuilding (it's a plain shell script)
- `./bin/build-vm terminal` — fast VM with host Nix store mounted via 9P
- `./bin/virtual-machine --name keystone-test-vm --start` — full Libvirt VM with Secure Boot + TPM

See `docs/os/testing-vm.md` for full VM testing procedure.
