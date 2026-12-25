# AirPlay Dual Mode (System + User), Scoped Avahi, and Narrowed Firewall

Refactored `modules/os/airplay.nix` (`keystone.os.services.airplay`) to support both headless/NAS and desktop PipeWire hosts:

- Added `mode = "system" | "user"` (default `"system"`):
  - `"system"` runs `shairport-sync.service` as a dedicated system user (default `audioOutput = "alsa"`), preserving headless/NAS behavior.
  - `"user"` runs `systemd.user.services.shairport-sync` inside the desktop user's session (default `audioOutput = "pipewire"`), while keeping `nqptp.service` as a system service for privileged UDP ports 319-320.
  - Added an assertion preventing `mode = "system"` with `audioOutput = "pipewire"`.
- Scoped Avahi announcements via `services.avahi.settings.server.allow-interfaces` (using `mkDefault` from `allowedInterfaces`) so mDNS is not advertised on virtual interfaces (`cni0`, `flannel.1`, `lo`).
- Narrowed firewall rules on `allowedInterfaces`: dropped TCP 5353 (mDNS is UDP-only), dropped the wide `32768-60999` TCP/UDP ranges, and pinned `udp_port_base` (default `6001`) and `udp_port_range` (default `10`) in a generated `shairport-sync.conf`.
- Added `tests/module/airplay-evaluation.nix` and wired it into `flake.nix` checks.
