# OS warning cleanup

- Use the current NixOS Avahi settings to preserve address, domain, HINFO,
  workstation, and user-service publishing without obsolete options.
- Warn about SMART textfile scraping only when both the NixOS node exporter
  and Grafana Alloy are disabled.
- Keep VM zvol device nodes root-owned. On add and change events, replace the
  device ACL with read/write access for the matching dataset user. This also
  works without an active logind seat.
- Keep the KSC-001.4 hardware-key findings required by the existing tests.

Module evaluation covers Avahi publishing and warnings, the SMART collector
warning combinations, and per-user zvol rules. Zvol access still needs
verification on a ZFS host after activation.

**Observability** — The SMART collector warning accounts for an enabled Alloy
service. Metric names and output paths are unchanged.

**Product metrics** — N/A.
