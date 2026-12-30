# Local consumer services in `ks update`

API 1 consumers can report pending operator-side work with
`has_local_services(host)` and apply it with `apply_local_services(...)`.
Consumers that expose only an idempotent apply hook can determine whether
work is pending inside the hook, as in ncrmro/ks-config#1070. The updater
runs eligible local work after successful signed processing and rechecks
the pending hook if a signed apply callback already ran.

A service-only update with no pending signed bundle skips host SSH probes,
heartbeats, and YubiKey approval. Normal switch planning still reads the
running generation to detect out-of-band OS rollback and fails closed if
the required probe fails. Use `ks update --services-only <host>` when only
service reconciliation is intended.

## Verification

Unit coverage exercises the local-only path, mixed signed and local work,
legacy integrations, and failure of the normal switch generation probe.
The `ks` Nix package builds with the change.

## Observability

N/A

## Product metrics

N/A
