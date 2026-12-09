# Keystone Server Module
#
# Nix manages only the host. Applications run in Kubernetes, so this module
# no longer configures a reverse proxy, certificates, or any service. It
# remains as the `server` export for `kind = "server"` hosts and carries the
# Headscale DNS options (`keystone.headscale.{enable,dnsRecords,extraRecords}`).
{ ... }:
{
  imports = [
    ./headscale/dns-import.nix
  ];
}
