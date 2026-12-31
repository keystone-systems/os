# Restore automatic timezone updates on GNOME laptops

When automatic-timezoned is enabled, allow its system GeoClue agent to
register before login. GNOME disables the session demo agent, so Keystone
adds the system agent's desktop ID while retaining the default whitelist.
The timezone service retries after failures with a 30-second delay, and
hosts can override the restart policy.

A NixOS evaluation check exercises GNOME's session-agent setting, the
rendered GeoClue whitelist, and the timezone unit's restart policy. It also
checks that disabling the service removes its unit and whitelist entry.
Runtime validation on the affected laptop requires deploying the change.

Observability: Existing systemd unit failure alert for automatic-timezoned.
Product metrics: N/A
