# SMART metrics with an external collector

`keystone.os.observability.smartMetrics.externalCollector` declares that a
collector outside NixOS reads the SMART textfile from the configured directory.
A host can keep both NixOS exporters disabled when a collector such as a
Kubernetes node-exporter DaemonSet already reads that directory.

Without a local or declared external collector, evaluation still warns about
the missing scrape path. The module evaluation check covers both cases.

Observability and product metrics are unchanged by the option. The producer,
metric names, and scrape endpoint retain their existing configuration.

The SSH installer uses the current Avahi publication setting, matching the
OS module and preserving mDNS publication for installer discovery.
